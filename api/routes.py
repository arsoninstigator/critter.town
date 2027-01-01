"""http surface.

one rule: the api holds no logic, it maps http onto the services and maps the
`CritterTownError` ladder onto status codes. anything that needs behaviour belongs in
a service so the worker, the cli and tests all get it.

groups:
  /crews        teams, agents, persistent computers, shared context
  /tasks        kanban board, events, dispatch
  /a2a          message send, review queue, review decisions, inbox, log
  /workflows    dag save/validate/run/resume
  /schedules    interval and cron schedules
  /sagas        a step sequence with defined undos, rolled back in reverse
  /polls        check an external system on an interval until a rule stops it
  /channels     rooms, each with its own board and conversation
  /departments  the org chart, coordinator routing, escalation
  /pov          the workspace as one agent sees it (board, calendar, inbox)
  /triggers     event -> queued action rules
  /shift-plans  coverage rotations, and the handoffs between them
  /audit        the per-agent hash-chained provenance trail
  /ui/pov       the served point-of-view switcher and profile editor
  /ui/isolation the page about two agents drifting into one profile
  /profile      per-agent skills, scope, memory, perms, tools, vertical, spawn policy
  /ops          health, providers, queue tick, worker drain, counts
  /imports      read an agent from another tool's format, and export one back
"""

from __future__ import annotations

from typing import Any

from fastapi import Body, FastAPI, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from comms import human as a2a_human
from ingredients.relay import overview
from comms import protocol as a2a_spec
from agents.agent_imports import AGENT_SOURCES, adopt, export_agent, import_agent
from agents.context import SLICES
from work.liveness import violations
from work import roster as formation
from work import skills as skills_module
from work import templates as templates_module
from manage import attest
from work import topology
from core.app import App, build_app
from core.db import now
from comms.events import Event
from core.errors import Conflict, CritterTownError, NotFound, ValidationError
from agents.importers import SOURCES, import_workflow
from manage.knowledge.base import KINDS as KNOWLEDGE_KINDS
from manage.knowledge.service import ADAPTERS
from api.pages import ISOLATION_PAGE, POV_PAGE, gate_page


def create_api(app: App | None = None) -> FastAPI:
    app = app or build_app()
    api = FastAPI(
        title="crittertown",
        version="0.1.0",
        description="agent crews with persistent computers, reviewable a2a, and visual workflows",
    )

    @api.middleware("http")
    async def require_token(request: Request, call_next):
        """single shared token. the backend is meant to sit behind your own auth
        proxy; this is the floor, not a user model."""
        token = app.settings.api_token
        public = request.url.path == "/health" or request.url.path.startswith("/g/")
        if not token or public or request.method == "OPTIONS":
            return await call_next(request)
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        supplied = supplied or request.headers.get("x-crittertown-token", "")
        if supplied != token:
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        return await call_next(request)

    @api.exception_handler(CritterTownError)
    async def _handle(request: Request, exc: CritterTownError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=exc.to_dict())

    def body(payload: Any) -> dict:
        if not isinstance(payload, dict):
            raise ValidationError("request body must be a json object")
        return payload

    # ---- ops ----------------------------------------------------------
    @api.get("/health")
    def health() -> dict:
        return {"ok": True, "counts": app.counts(), "providers": app.registry.status()}

    @api.get("/health/ready")
    def health_ready(response: Response) -> dict:
        """the store answers, or this is not ready. /health says the process is up, which
        a container can be while its database is missing; this is the one a load balancer
        should read, so it fails instead of reporting a cheerful count of zero."""
        try:
            row = app.store.one("select 1 as one")
            ready = bool(row and row["one"] == 1)
        except Exception as exc:  # noqa: BLE001 - a broken store is the answer, not a crash
            response.status_code = 503
            return {"ok": False, "store": f"{type(exc).__name__}: {exc}"[:200]}
        if not ready:
            response.status_code = 503
        return {"ok": ready, "store": "ok"}

    @api.get("/providers")
    def providers() -> dict:
        return {"providers": app.registry.status(), "broker": app.settings.broker}

    @api.get("/services")
    def services() -> dict:
        """the self-hosted tools crittertown plugs into: your n8n, your dify."""
        return {"services": app.services.status()}

    @api.post("/ops/tick")
    def tick() -> dict:
        jobs = app.scheduler.tick()
        return {"enqueued": jobs, "queue": app.worker.broker.stats()}

    @api.post("/ops/process")
    def process(limit: int = Query(10, ge=1, le=100)) -> dict:
        return {"results": app.worker.process(limit)}

    # ---- crews --------------------------------------------------------
    @api.post("/crews")
    def create_crew(payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.crews.create_team(
            name=data.get("name", ""),
            mission=data.get("mission", ""),
            review_mode=data.get("review_mode", app.settings.default_review_mode),
            orchestration=data.get("orchestration"),
        )

    @api.get("/crews")
    def list_crews() -> dict:
        return {"crews": app.crews.list_teams()}

    @api.get("/crews/{team_id}")
    def get_crew(team_id: str) -> dict:
        team = app.crews.get_team(team_id)
        team["agents"] = app.crews.list_agents(team_id)
        team["a2a"] = app.a2a.stats(team_id)
        team["context"] = app.crews.context(team_id)["values"]
        return team

    @api.patch("/crews/{team_id}")
    def update_crew(team_id: str, payload: dict = Body(...)) -> dict:
        return app.crews.update_team(team_id, **body(payload))

    @api.post("/crews/{team_id}/agents")
    def add_agent(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.crews.add_agent(
            team_id=team_id,
            name=data.get("name", ""),
            role=data.get("role", ""),
            model=data.get("model", ""),
            system_prompt=data.get("system_prompt", ""),
            skills=data.get("skills") or [],
            tools=data.get("tools") or [],
            runtime=data.get("runtime"),
            teams=data.get("teams") or [],
            specializations=data.get("specializations") or [],
            verticals=data.get("verticals") or [],
            persistence=data.get("persistence"),
            kind=data.get("kind") or "general",
            # hiring a worker we do not run is the same call as hiring one we do
            hosting=data.get("hosting") or "local",
        )

    @api.get("/crews/{team_id}/agents")
    def list_agents(team_id: str, include_members: bool = Query(True)) -> dict:
        return {"agents": app.crews.list_agents(team_id, include_members=include_members)}

    # ---- identity, teams, specializations, persistence -----------------
    @api.get("/agents/{agent_id}/teams")
    def agent_teams(agent_id: str) -> dict:
        return {"agent_id": agent_id, "teams": app.crews.teams_of(agent_id)}

    @api.post("/crews/{team_id}/agents/{agent_id}")
    def join_crew(team_id: str, agent_id: str, payload: dict = Body(default={})) -> dict:
        return app.crews.join_team(agent_id, team_id, role=body(payload or {}).get("role", ""))

    @api.delete("/crews/{team_id}/agents/{agent_id}")
    def leave_crew(team_id: str, agent_id: str) -> dict:
        return app.crews.leave_team(agent_id, team_id)

    @api.post("/agents/{agent_id}/specializations")
    def set_specializations(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.crews.set_specializations(
            agent_id, specializations=data.get("specializations"), verticals=data.get("verticals")
        )

    @api.post("/agents/{agent_id}/persistence")
    def set_persistence(agent_id: str, payload: dict = Body(...)) -> dict:
        return app.crews.set_persistence(agent_id, body(payload).get("mode", ""))

    @api.get("/agents/by-agentid/{agentid}")
    def agent_by_agentid(agentid: str) -> dict:
        return app.crews.by_agentid(agentid)

    @api.get("/agents/{agent_id}/principal")
    def agent_principal(agent_id: str) -> dict:
        """the agent seen from both sides: the key that signs room events and the key
        that signs audit rows, and whether they are still the same one."""
        principal = app.audit.paired(agent_id)
        principal["agent"] = {
            k: app.crews.get_agent(agent_id)[k]
            for k in ("id", "name", "role", "agent_key", "agentid", "teams", "persistence",
                      "specializations", "verticals")
        }
        return principal

    # ---- attestation ---------------------------------------------------
    @api.get("/agents/{agent_id}/attestation")
    def agent_attestation(agent_id: str) -> dict:
        return app.audit.export(agent_id)

    @api.post("/attestations/verify")
    def verify_attestation(payload: dict = Body(...)) -> dict:
        from manage import attest

        bundle = body(payload if isinstance(payload, dict) else {})
        entries = bundle.get("entries") or []
        return attest.verify_entries(entries)

    @api.get("/workflows/{workflow_id}/attestation")
    def workflow_attestation(workflow_id: str) -> dict:
        return app.audit.workflow_attestation(workflow_id)

    # ---- spawning ------------------------------------------------------
    @api.post("/agents/{agent_id}/spawn")
    def spawn_subagent(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        if data.get("lanes"):
            return app.profile.spawn_fan_out(
                agent_id, list(data["lanes"]), task_id=data.get("task_id"),
                role=data.get("role", ""), vertical=data.get("vertical"),
                persistence=data.get("persistence"),
            )
        return app.profile.spawn(
            agent_id, data.get("name", ""), role=data.get("role", ""), mode=data.get("mode"),
            task_id=data.get("task_id"),
            vertical=data.get("vertical"), index=int(data.get("index") or 0),
            specializations=data.get("specializations"),
            persistence=data.get("persistence"),
        )

    @api.post("/agents/{agent_id}/fan-in")
    def fan_in(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.profile.fan_in(agent_id, data.get("task_id", ""), data.get("results") or {})

    # ---- browser -------------------------------------------------------
    @api.get("/browser/providers")
    def browser_providers() -> dict:
        return {"providers": app.browsers.status()}

    @api.post("/agents/{agent_id}/browser")
    def open_browser(agent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.browsers.open(agent_id, data.get("spec") or {}, scope=data.get("scope"),
                                 task_id=data.get("task_id"))

    @api.get("/agents/{agent_id}/browser")
    def list_browsers(agent_id: str, state: str | None = None) -> dict:
        return {"sessions": app.browsers.list(agent_id, state=state)}

    @api.delete("/browser/sessions/{session_id}")
    def close_browser(session_id: str) -> dict:
        return app.browsers.close(session_id)

    @api.post("/agents/{agent_id}/browser/run")
    def run_browser(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.browsers.run(agent_id, data.get("task", ""), spec=data.get("spec") or {},
                                task_id=data.get("task_id"), session_id=data.get("session_id"))

    @api.post("/agents/{agent_id}/computer")
    def ensure_computer(agent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.crews.ensure_computer(agent_id, data.get("spec"))

    @api.get("/agents/{agent_id}/computer")
    def get_computer(agent_id: str) -> dict:
        computer = app.crews.get_computer(agent_id)
        if not computer:
            raise ValidationError("this agent has no computer provisioned yet")
        return computer

    # ---- rails on what the answer carries ---------------------------------
    # a rail is a no decided in advance, so it can be checked at 3am. the output rail is
    # the only one that runs after the model speaks, and the only one that can see a
    # secret pasted into a message.
    @api.post("/crews/{team_id}/rails/check-output")
    def check_output(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.guardrails.check_output(
            team_id, str(data.get("text") or ""),
            agent_id=str(data.get("agent_id") or ""),
            context={"foreign_refs": data.get("foreign_refs") or []})

    @api.get("/crews/{team_id}/rail-refusals")
    def rail_refusals(team_id: str, limit: int = Query(50)) -> dict:
        return {"refusals": app.guardrails.refusals(team_id, limit=limit)}

    # ---- the holdout wall ------------------------------------------------
    # the criteria a crew is measured on. the state route answers how many and how it went,
    # never what they say: the wall is only a wall if the reading is rationed on the api too.
    @api.post("/crews/{team_id}/holdout")
    def seal_holdout(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.holdout.seal(team_id, data.get("scenarios") or [],
                                actor=str(data.get("actor", "owner")))

    @api.get("/crews/{team_id}/holdout")
    def read_holdout_state(team_id: str) -> dict:
        return app.holdout.state(team_id)

    @api.post("/crews/{team_id}/holdout/run")
    def run_holdout(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        model = app.runner.model if getattr(app, "runner", None) is not None else None
        return app.holdout.run(team_id, model, actor=str(data.get("actor", "owner")))

    @api.get("/crews/{team_id}/holdout/verify")
    def verify_holdout(team_id: str) -> dict:
        return app.holdout.verify(team_id)

    @api.get("/crews/{team_id}/holdout/access")
    def holdout_access(team_id: str, limit: int = Query(50)) -> dict:
        return {"access": app.holdout.access(team_id, limit=limit)}

    # the visible half of the criteria, and the distance to the sealed half. passing the
    # examples a crew could read accepts nothing
    @api.get("/crews/{team_id}/holdout/public")
    def read_public_examples(team_id: str) -> dict:
        return {"examples": app.holdout.public(team_id)}

    @api.post("/crews/{team_id}/holdout/public")
    def write_public_examples(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload or {})
        return app.holdout.set_public(team_id, data.get("examples") or [],
                                      actor=str(data.get("actor", "owner")))

    @api.post("/crews/{team_id}/holdout/gap")
    def measure_holdout_gap(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        model = app.runner.model if getattr(app, "runner", None) is not None else None
        return app.holdout.gap(
            team_id, model, actor=str(data.get("actor", "owner")),
            min_scenarios=int(data.get("min_scenarios", 4)),
            min_holdout_rate=float(data.get("min_holdout_rate", 0.8)),
            max_gap=float(data.get("max_gap", 0.25)))

    @api.get("/crews/{team_id}/holdout/gap")
    def list_holdout_gaps(team_id: str, limit: int = Query(20)) -> dict:
        return {"gaps": app.holdout.gaps(team_id, limit=limit)}

    @api.get("/crews/{team_id}/holdout/acceptance")
    def holdout_acceptance(team_id: str) -> dict:
        return app.holdout.acceptance(team_id)

    # the decisions a crew builds on. a statement is a claim with a kind, a subject and a
    # decider, and two active claims on one subject that disagree are a contradiction, computed
    # from the declared subject rather than judged from the prose
    @api.post("/crews/{team_id}/statements")
    def write_statement(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload or {})
        return app.ledger.propose(
            team_id, str(data.get("text") or ""), drift=str(data.get("drift") or "logic"),
            subject=str(data.get("subject") or ""), source=str(data.get("source") or ""),
            source_kind=str(data.get("source_kind") or "note"),
            actor=str(data.get("actor") or "owner"),
            supersedes=str(data.get("supersedes") or ""))

    @api.get("/crews/{team_id}/statements")
    def list_statements(team_id: str, drift: str = Query(""), status: str = Query("active"),
                        limit: int = Query(100)) -> dict:
        app.crews.get_team(team_id)
        return {"statements": app.ledger.statements(team_id, drift=drift, status=status,
                                                    limit=limit)}

    @api.get("/crews/{team_id}/statements/contradictions")
    def list_contradictions(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return {"contradictions": app.ledger.contradictions(team_id)}

    @api.post("/crews/{team_id}/statements/check")
    def check_statements(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        subjects = data.get("subjects") or []
        if isinstance(subjects, str):
            subjects = [subjects]
        return app.ledger.check(team_id, subjects=list(subjects),
                                text=str(data.get("text") or ""),
                                task_id=str(data.get("task_id") or ""),
                                actor=str(data.get("actor") or "owner"))

    @api.get("/statements/{statement_id}")
    def read_statement(statement_id: str) -> dict:
        return app.ledger.get(statement_id)

    @api.post("/statements/{statement_id}/settle")
    def settle_statement(statement_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.ledger.settle(statement_id, actor=str(data.get("actor") or "owner"),
                                 note=str(data.get("note") or ""))

    @api.post("/statements/{statement_id}/retire")
    def retire_statement(statement_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.ledger.retire(statement_id, reason=str(data.get("reason") or ""),
                                 actor=str(data.get("actor") or "owner"))

    @api.get("/cards/{task_id}/statements")
    def card_statements(task_id: str) -> dict:
        return app.ledger.for_card(task_id)

    # model capacity: the allowance a provider gives a key, spread across a crew's lanes
    @api.post("/crews/{team_id}/lanes")
    def connect_lane(team_id: str, body: dict) -> dict:
        app.crews.get_team(team_id)
        return app.capacity.connect(
            team_id, body.get("label", ""), body.get("provider", ""), body.get("base_url", ""),
            body.get("model", ""), body.get("token_env", ""), body.get("limits"),
            body.get("weight", 1.0), body.get("models"), body.get("reset"))

    @api.get("/crews/{team_id}/lanes")
    def list_lanes(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.capacity.reading(team_id)

    @api.post("/lanes/{lane_id}/limits")
    def set_lane_limits(lane_id: str, body: dict) -> dict:
        return app.capacity.set_limits(lane_id, body.get("limits"))

    @api.post("/lanes/{lane_id}/models")
    def set_lane_models(lane_id: str, body: dict) -> dict:
        return app.capacity.set_models(lane_id, body.get("models"))

    @api.post("/lanes/{lane_id}/reset")
    def set_lane_reset(lane_id: str, body: dict) -> dict:
        return app.capacity.set_reset(lane_id, body.get("reset"))

    @api.post("/lanes/{lane_id}/state")
    def set_lane_state(lane_id: str, body: dict) -> dict:
        return app.capacity.set_state(lane_id, body.get("state", ""))

    @api.get("/crews/{team_id}/lanes/pick")
    def pick_lane(team_id: str, model: str | None = Query(None),
                  need_tokens: int = Query(0)) -> dict:
        app.crews.get_team(team_id)
        return app.capacity.pick(team_id, model=model, need_tokens=need_tokens)


    @api.get("/crews/{team_id}/lanes/share")
    def lane_share(team_id: str, window: str = Query("day")) -> dict:
        app.crews.get_team(team_id)
        return {"team_id": team_id, "window": window,
                "share": app.capacity.share(team_id, window=window)}

    # an escalation: four lines, a ladder, and the default taken if nobody answers
    @api.post("/agents/{agent_id}/escalations")
    def raise_escalation(agent_id: str, body: dict) -> dict:
        return app.escalations.raise_(
            agent_id, body.get("category", ""), body.get("what_happened", ""),
            body.get("already_tried", ""), body.get("decision_needed", ""),
            body.get("default_action", ""), body.get("default_after_minutes", 0),
            body.get("task_id"))

    @api.get("/crews/{team_id}/escalations")
    def list_escalations(team_id: str, state: str | None = Query(None)) -> dict:
        app.crews.get_team(team_id)
        return {"team_id": team_id, "escalations": app.escalations.list(team_id, state=state)}

    @api.get("/crews/{team_id}/escalations/reading")
    def escalation_reading(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.escalations.reading(team_id)

    @api.post("/escalations/{escalation_id}/answer")
    def answer_escalation(escalation_id: str, body: dict) -> dict:
        return app.escalations.answer(escalation_id, body.get("by", ""), body.get("answer", ""))

    @api.post("/escalations/{escalation_id}/withdraw")
    def withdraw_escalation(escalation_id: str, body: dict) -> dict:
        return app.escalations.withdraw(escalation_id, body.get("agent_id", ""))

    @api.post("/crews/{team_id}/escalations/tick")
    def tick_escalations(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.escalations.tick(team_id)

    # the second axis of the org chart: surface ownership, proposals, blocs, wings and vetoes
    @api.get("/crews/{team_id}/org/axis")
    def org_axis(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.axis.reading(team_id)

    @api.post("/crews/{team_id}/org/surfaces")
    def register_surface(team_id: str, body: dict) -> dict:
        app.crews.get_team(team_id)
        return app.axis.register_surface(
            team_id, body.get("name", ""), body.get("owner_department_id", ""),
            body.get("evidence") or [], body.get("purpose", ""))

    @api.get("/crews/{team_id}/org/surfaces/{name}/access/{agent_id}")
    def surface_access(team_id: str, name: str, agent_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.axis.may_act(agent_id, name)

    @api.post("/crews/{team_id}/org/proposals")
    def propose_change(team_id: str, body: dict) -> dict:
        app.crews.get_team(team_id)
        return app.axis.propose(body.get("agent_id", ""), body.get("surface", ""),
                                body.get("change", ""), body.get("task_id"))

    @api.get("/crews/{team_id}/org/proposals")
    def list_proposals(team_id: str, state: str | None = Query(None),
                       task_id: str | None = Query(None)) -> dict:
        app.crews.get_team(team_id)
        return {"team_id": team_id,
                "proposals": app.axis.proposals(team_id, state=state, task_id=task_id)}

    @api.post("/org/proposals/{proposal_id}/settle")
    def settle_proposal(proposal_id: str, body: dict) -> dict:
        return app.axis.settle(proposal_id, body.get("agent_id", ""),
                               bool(body.get("accept")), body.get("answer", ""))

    @api.post("/crews/{team_id}/org/blocs")
    def form_bloc(team_id: str, body: dict) -> dict:
        app.crews.get_team(team_id)
        return app.axis.form_bloc(team_id, body.get("name", ""), body.get("objective", ""),
                                  body.get("department_ids") or [], body.get("closes_at", 0))

    @api.post("/org/blocs/{bloc_id}/lend")
    def lend_seat(bloc_id: str, body: dict) -> dict:
        return app.axis.lend(bloc_id, body.get("agent_id", ""), body.get("expires_at"))

    @api.post("/org/blocs/{bloc_id}/close")
    def close_bloc(bloc_id: str) -> dict:
        return app.axis.close_bloc(bloc_id)

    @api.post("/crews/{team_id}/org/wings")
    def create_wing(team_id: str, body: dict) -> dict:
        app.crews.get_team(team_id)
        extra = {k: v for k, v in body.items() if k not in ("name", "domain", "agent_ids", "cadence")}
        return app.axis.create_wing(team_id, body.get("name", ""), body.get("domain", ""),
                                    body.get("agent_ids") or [], body.get("cadence", ""), **extra)

    @api.post("/org/wings/{wing_id}/veto")
    def veto_card(wing_id: str, body: dict) -> dict:
        return app.axis.veto(wing_id, body.get("agent_id", ""), body.get("task_id", ""),
                             body.get("reason", ""))

    @api.post("/org/vetoes/{veto_id}/lift")
    def lift_veto(veto_id: str, body: dict) -> dict:
        return app.axis.lift(veto_id, body.get("agent_id", ""))

    # what the crew can reach, read off its own rows, and the risks a person accepted with a date
    @api.get("/crews/{team_id}/posture")
    def crew_posture(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.posture.reading(team_id)

    @api.get("/crews/{team_id}/posture/inventory")
    def crew_inventory(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.posture.inventory(team_id)

    @api.get("/crews/{team_id}/posture/findings")
    def crew_findings(team_id: str, severity: str | None = Query(None)) -> dict:
        app.crews.get_team(team_id)
        found = app.posture.findings(team_id)
        if severity:
            found = [f for f in found if f["severity"] == severity]
        return {"team_id": team_id, "count": len(found), "findings": found}

    @api.post("/crews/{team_id}/posture/dismiss")
    def dismiss_finding(team_id: str, body: dict) -> dict:
        app.crews.get_team(team_id)
        return app.posture.dismiss(team_id, body.get("key", ""), body.get("owner", ""),
                                   body.get("reason", ""), body.get("until", 0))

    @api.get("/crews/{team_id}/posture/dismissals")
    def crew_dismissals(team_id: str, include_expired: bool = Query(True)) -> dict:
        app.crews.get_team(team_id)
        rows = app.posture.dismissals(team_id, include_expired=include_expired)
        return {"team_id": team_id, "count": len(rows), "dismissals": rows}

    # a card of a given kind owes something before it may move, and an open question is a
    # record with an asker rather than a comment somebody has to remember
    @api.post("/cards/{task_id}/questions")
    def ask_question(task_id: str, body: dict) -> dict:
        return app.phases.ask(task_id, body.get("text", ""), body.get("asked_by", ""))

    @api.get("/cards/{task_id}/questions")
    def card_questions(task_id: str, status: str | None = Query(None)) -> dict:
        rows = app.phases.questions(task_id, status=status)
        return {"task_id": task_id, "count": len(rows), "questions": rows}

    @api.post("/questions/{question_id}/answer")
    def answer_question(question_id: str, body: dict) -> dict:
        return app.phases.answer(question_id, body.get("text", ""), body.get("by", ""))

    @api.post("/questions/{question_id}/drop")
    def drop_question(question_id: str, body: dict) -> dict:
        return app.phases.drop(question_id, body.get("why", ""), body.get("by", ""))

    @api.get("/crews/{team_id}/questions")
    def crew_questions(team_id: str, status: str = Query("open")) -> dict:
        app.crews.get_team(team_id)
        return app.phases.crew_questions(team_id, status=status)

    @api.get("/cards/{task_id}/readiness")
    def card_readiness(task_id: str, to: str | None = Query(None)) -> dict:
        return app.phases.readiness(task_id, to_column=to)

    @api.post("/cards/{task_id}/phase-waivers")
    def waive_phase(task_id: str, body: dict) -> dict:
        return app.phases.waive(task_id, body.get("column", ""), body.get("reason", ""),
                                by=body.get("by", "owner"), by_kind=body.get("by_kind", "human"))

    @api.get("/cards/{task_id}/phase-waivers")
    def card_waivers(task_id: str) -> dict:
        rows = app.phases.waivers(task_id)
        return {"task_id": task_id, "count": len(rows), "waivers": rows}

    # what a run reached for, against what it was provisioned with. an advantage that came
    # through a channel nobody provisioned is real and is not reproducible
    @api.get("/crews/{team_id}/readable")
    def crew_readable(team_id: str, days: float = Query(7)) -> dict:
        app.crews.get_team(team_id)
        until = now()
        return app.readable.for_crew(team_id, since=until - days * 86400.0, until=until)

    @api.get("/cards/{task_id}/readable")
    def card_readable(task_id: str) -> dict:
        return app.readable.for_card(task_id)

    @api.get("/runs/{run_id}/readable")
    def run_readable(run_id: str, record: bool = Query(False)) -> dict:
        return app.readable.for_run(run_id, record=record)

    # ---- the crew's trail, in one order --------------------------------
    # per-agent chains say what one agent did; the crew chain says what happened, in what
    # order, across agents. jsonl because an audit you cannot grep is one you must trust.
    @api.get("/crews/{team_id}/audit.jsonl")
    def export_crew_audit_jsonl(team_id: str, limit: int = Query(100000, ge=1)) -> Response:
        bundle = app.audit.export_team(team_id, limit=limit)
        return Response(content=app.audit.to_jsonl(bundle["entries"]),
                        media_type="application/x-ndjson")

    @api.post("/crews/{team_id}/audit/verify")
    def verify_crew_audit(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        if data.get("jsonl"):
            # checked as it arrived: no database, no trust in whoever sent it
            return app.audit.verify_bundle(app.audit.from_jsonl(str(data["jsonl"])))
        return {"crew": app.audit.verify_crew(team_id),
                "agents": {a["id"]: app.audit.verify(a["id"])
                           for a in app.crews.list_agents(team_id)}}

    # ---- crew templates -------------------------------------------------
    # a crew as a document: out for handing over, in for standing one up, and the skeleton
    # for the question "what is the least a crew can be".
    @api.get("/crews/{team_id}/template")
    def export_template(team_id: str) -> dict:
        return app.templates.export(team_id)

    @api.post("/crews/{team_id}/template")
    def import_template(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        doc = data.get("template") if isinstance(data.get("template"), dict) else data
        return app.templates.import_document(team_id, doc, actor=str(data.get("actor", "owner")))

    @api.get("/templates/skeleton")
    def read_skeleton(name: str = Query("skeleton")) -> dict:
        return templates_module.skeleton(name)

    @api.post("/crews/skeleton")
    def stand_up_skeleton(payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        doc = data.get("template") if isinstance(data.get("template"), dict) else None
        return app.templates.stand_up(str(data.get("name") or "skeleton"), doc=doc,
                                      actor=str(data.get("actor", "owner")))

    # ---- skills ---------------------------------------------------------
    # a skill is a SKILL.md: a name, a description that says when to use it, and a body.
    # the list route answers level 1 only, because that is what a caller needs to choose.
    @api.post("/crews/{team_id}/skills")
    def create_skill(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.skills.create(
            team_id,
            text=str(data.get("text") or ""),
            name=str(data.get("name") or ""),
            description=str(data.get("description") or ""),
            body=str(data.get("body") or ""),
            allowed_tools=data.get("allowed_tools") or [],
            agents=data.get("agents") or [],
            origin=str(data.get("origin") or "authored"),
            source=str(data.get("source") or ""),
        )

    # the skills the tool ships, so a crew can be taught how to use the tool without
    # being re-imported. pad's lesson: a board with a REST surface and no skill telling
    # an agent how to drive it is a board agents use badly.
    @api.get("/skills/shipped")
    def shipped_skills() -> dict:
        out = []
        for text in templates_module.SHIPPED_SKILLS:
            parsed = skills_module.validate(skills_module.parse_skill_md(text))
            out.append({"name": parsed["name"], "description": parsed["description"],
                        "body": parsed["body"], "text": text})
        return {"skills": out}

    @api.post("/crews/{team_id}/skills/shipped")
    def install_shipped_skill(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        wanted = str(data.get("name") or "").strip()
        for text in templates_module.SHIPPED_SKILLS:
            parsed = skills_module.validate(skills_module.parse_skill_md(text))
            if parsed["name"] != wanted:
                continue
            taken = {s["name"] for s in app.skills.list(team_id, include_disabled=True)}
            if wanted in taken:
                raise Conflict(f"this crew already has a skill called '{wanted}'",
                               reason="skill_already_installed")
            return app.skills.create(team_id, text, origin="shipped")
        raise ValidationError(f"no shipped skill is called '{wanted}'",
                              reason="unknown_shipped_skill",
                              available=[skills_module.validate(
                                  skills_module.parse_skill_md(s))["name"]
                                  for s in templates_module.SHIPPED_SKILLS])

    # a mandate says how a seat works. naming the card in front of it is how a seat
    # becomes a script for one card, so the check is runnable before a person saves the
    # instructions, not only at dispatch
    @api.post("/crews/{team_id}/mandate/check")
    def check_mandate(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        agent_id = str(data.get("agent_id") or "").strip()
        task_id = str(data.get("task_id") or "").strip()
        if not agent_id or not task_id:
            raise ValidationError("a check needs an agent_id and a task_id",
                                  reason="missing_target")
        return app.mandate.check(team_id, agent_id, task_id)

    @api.patch("/cards/{task_id}")
    def edit_card(task_id: str, payload: dict = Body(...)) -> dict:
        return app.kanban.edit(task_id, body(payload), actor=str(body(payload).get("actor") or "owner"))

    # ---- premises and waivers -------------------------------------------
    # what a run was made from, hashed at dispatch and compared later. a card that closes
    # against a brief, a knowledge entry or a parent result that moved is drift, and the
    # sweep names it rather than reopening anything on its own
    @api.get("/cards/{task_id}/premises")
    def card_premises(task_id: str, run_id: str = Query("")) -> dict:
        return {"premises": app.witness.for_task(task_id, run_id=run_id)}

    @api.get("/cards/{task_id}/drift")
    def card_drift(task_id: str) -> dict:
        return app.witness.drift(task_id)

    @api.get("/crews/{team_id}/drift")
    def crew_drift(team_id: str, limit: int = Query(200)) -> dict:
        app.crews.get_team(team_id)
        return app.witness.sweep(team_id, limit=limit)

    # a beat a card did not walk is written down, or the card does not leave review
    @api.post("/cards/{task_id}/waivers")
    def grant_waiver(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        task = app.kanban.get_task(task_id)
        return app.waivers.grant(task, beat=str(data.get("beat") or "review"),
                                 reason=str(data.get("reason") or ""),
                                 by=str(data.get("by") or "owner"))

    @api.get("/cards/{task_id}/waivers")
    def list_waivers(task_id: str) -> dict:
        return {"waivers": app.waivers.for_task(task_id)}

    @api.get("/crews/{team_id}/waivers")
    def crew_waivers(team_id: str, limit: int = Query(50)) -> dict:
        app.crews.get_team(team_id)
        return {"waivers": app.waivers.for_crew(team_id, limit=limit)}

    # a card whose parent never landed is not a card that failed: the chain is read before
    # the work is, so one broken step does not read as five
    @api.get("/cards/{task_id}/lineage")
    def card_lineage(task_id: str) -> dict:
        return app.lineage.of(app.kanban.get_task(task_id))

    @api.get("/crews/{team_id}/lineage")
    def crew_lineage(team_id: str, limit: int = Query(200)) -> dict:
        app.crews.get_team(team_id)
        return app.lineage.inherited(team_id, limit=limit)

    # what a correct outcome cost. volume is not the measure: a card that needed three
    # attempts and two rejections is one correct outcome at three attempts' cost
    @api.get("/crews/{team_id}/efficiency")
    def crew_efficiency(team_id: str, days: float = Query(7), compare: bool = Query(True),
                        durability_days: float = Query(7)) -> dict:
        app.crews.get_team(team_id)
        until = now()
        report = app.efficiency.for_crew(team_id, since=until - days * 86400.0, until=until,
                                         durability_days=durability_days)
        if compare:
            # the baseline is the same measurement over the previous window of equal length,
            # not a published number from somewhere else
            report["baseline"] = app.efficiency.compare_windows(
                team_id, days=days, durability_days=durability_days)
        return report

    @api.get("/cards/{task_id}/efficiency")
    def card_efficiency(task_id: str) -> dict:
        return app.efficiency.for_card(task_id)

    # where a card's work went, and what a rejection changed on it. a rejection answered by
    # rewriting a field to what it already said is a round trip that taught nobody anything
    @api.get("/crews/{team_id}/distribution")
    def crew_distribution(team_id: str, days: float = Query(7),
                          limit: int = Query(50)) -> dict:
        app.crews.get_team(team_id)
        until = now()
        return app.distribution.for_crew(team_id, since=until - days * 86400.0, until=until,
                                         limit=limit)

    @api.get("/cards/{task_id}/distribution")
    def card_distribution(task_id: str) -> dict:
        return app.distribution.for_card(task_id)

    # a wake is a reason for a card to be worked. raising one records the reason before
    # anything acts on it, so a trigger that fires while another agent holds the card is
    # joined or kept rather than lost
    @api.post("/crews/{team_id}/wakes")
    def raise_wake(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        task_id = str(data.get("task_id") or "").strip()
        if not task_id:
            raise ValidationError("a wake needs a task_id", reason="missing_task")
        task = app.kanban.get_task(task_id)
        if task["team_id"] != team_id:
            raise ValidationError("that card belongs to another crew", reason="wrong_crew")
        return app.wakes.admit(task, agent_id=str(data.get("agent_id") or ""),
                               source=str(data.get("source") or "api"),
                               note=str(data.get("note") or ""))

    @api.get("/crews/{team_id}/wakes")
    def list_wakes(team_id: str, limit: int = Query(50)) -> dict:
        return {"wakes": app.wakes.open(team_id, limit=limit)}

    @api.get("/cards/{task_id}/mandate/vocabulary")
    def mandate_vocabulary(task_id: str) -> dict:
        task = app.kanban.get_task(task_id)
        vocabulary = app.mandate.vocabulary(task["team_id"], task_id)
        # the terms are the card's own, so this is the one view that says what a mandate
        # must not name. it is not the acceptance criteria: nothing is hidden here
        return {"task_id": task_id, "terms": vocabulary["terms"],
                "thick": vocabulary["thick"], "derived_from": vocabulary["derived_from"]}

    @api.get("/crews/{team_id}/skills")
    def list_skills(team_id: str, include_disabled: bool = Query(False),
                    agent_id: str = Query("")) -> dict:
        return {"skills": app.skills.list(team_id, include_disabled=include_disabled,
                                          agent_id=agent_id)}

    @api.get("/skills/{skill_id}")
    def get_skill(skill_id: str) -> dict:
        return app.skills.get(skill_id)

    @api.patch("/skills/{skill_id}")
    def patch_skill(skill_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.skills.patch(skill_id, enabled=data.get("enabled"),
                                agents=data.get("agents"))

    @api.delete("/skills/{skill_id}")
    def delete_skill(skill_id: str) -> dict:
        return app.skills.delete(skill_id)

    # level 2: the body, charged to this call and not to a slice
    @api.post("/skills/{skill_id}/load")
    def load_skill(skill_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        budget = int(data.get("budget") or 8000)
        return app.skills.load(skill_id, budget=budget)

    # level 3: one bundled file, read at the moment it is needed
    @api.post("/skills/{skill_id}/files")
    def add_skill_file(skill_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.skills.add_file(skill_id, str(data.get("path") or ""),
                                   str(data.get("content") or ""))

    @api.get("/skills/{skill_id}/files")
    def read_skill_file(skill_id: str, path: str = Query(...)) -> dict:
        return app.skills.read_file(skill_id, path)

    # ---- external agents ------------------------------------------------
    # a worker the platform does not run: it beats, and the answer is a card it now holds
    # or a reason there is nothing for it. the key is the agent's own, so a heartbeat cannot
    # be spent on somebody else's seat.
    @api.get("/agents/{agent_id}/heartbeat")
    def heartbeat_state(agent_id: str) -> dict:
        return app.heartbeat.state(agent_id)

    @api.post("/agents/{agent_id}/heartbeat")
    def heartbeat(agent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        ttl = float(data.get("ttl_seconds") or 900)
        return app.heartbeat.beat(
            agent_id, key=str(data.get("key", "")), ttl=ttl,
            attestation=str(data.get("signature", "")),
            at=float(data.get("at") or 0.0), nonce=str(data.get("nonce", "")))

    # a worker we do not run brings its own key; we keep the public half and nothing else
    @api.post("/agents/{agent_id}/identity")
    def register_external_identity(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        row = app.audit.keys.register_external(agent_id, str(data.get("pubkey", "")))
        return {"agent_id": agent_id, "pubkey": row["pubkey"], "custody": row["custody"],
                "agentid": attest.agentid_for(row["pubkey"])}

    @api.get("/agents/{agent_id}/identity")
    def read_identity(agent_id: str) -> dict:
        pubkey = app.audit.keys.public_key_of(agent_id)
        return {"agent_id": agent_id, "pubkey": pubkey,
                "custody": app.audit.keys.custody_of(agent_id),
                "agentid": attest.agentid_for(pubkey) if pubkey else "",
                "attested": bool(app.audit.keys.for_agent(agent_id))}

    @api.get("/agents/{agent_id}/inbox")
    def inbox(agent_id: str, limit: int = Query(50, ge=1, le=200)) -> dict:
        return {"messages": app.a2a.inbox(agent_id, limit=limit)}

    @api.get("/crews/{team_id}/context")
    def get_context(team_id: str) -> dict:
        return app.crews.context(team_id)

    @api.put("/crews/{team_id}/context")
    def put_context(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.crews.put_context(
            team_id, data.get("key", ""), data.get("value"), author=str(data.get("author", "owner"))
        )

    # ---- channels: rooms with their own board ------------------------
    @api.post("/crews/{team_id}/channels")
    def create_channel(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.channels.create(
            team_id=team_id,
            name=data.get("name", ""),
            purpose=data.get("purpose", ""),
            kind=data.get("kind", "channel"),
            members=data.get("members") or [],
            lead=data.get("lead_agent_id") or data.get("lead"),
        )

    @api.get("/crews/{team_id}/channels")
    def list_channels(team_id: str) -> dict:
        return app.channels.overview(team_id)

    @api.get("/channels/{channel_id}")
    def get_channel(channel_id: str) -> dict:
        return app.channels.get(channel_id)

    @api.patch("/channels/{channel_id}")
    def update_channel(channel_id: str, payload: dict = Body(...)) -> dict:
        return app.channels.update(channel_id, **body(payload))

    @api.post("/channels/{channel_id}/members")
    def join_channel(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        if not data.get("agent_id"):
            raise ValidationError("agent_id is required")
        return app.channels.join(channel_id, data["agent_id"], role=data.get("role", "member"))

    @api.delete("/channels/{channel_id}/members/{agent_id}")
    def leave_channel(channel_id: str, agent_id: str) -> dict:
        return app.channels.leave(channel_id, agent_id)

    @api.post("/channels/{channel_id}/messages")
    def post_message(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.channels.post(
            channel_id,
            data.get("body", ""),
            author_id=data.get("author_id", ""),
            author_kind=data.get("author_kind", "agent"),
            task_id=data.get("task_id"),
        )

    @api.get("/channels/{channel_id}/messages")
    def list_messages(
        channel_id: str,
        limit: int = Query(50, ge=1, le=200),
        task_id: str | None = None,
    ) -> dict:
        return {"messages": app.channels.messages(channel_id, limit=limit, task_id=task_id)}

    @api.get("/channels/{channel_id}/board")
    def channel_board(channel_id: str) -> dict:
        return app.channels.board(channel_id)

    # ---- rooms that follow the org -------------------------------------
    # ---- routing: who does it, and what has no owner -------------------
    @api.get("/crews/{team_id}/routing")
    def routing_ladder(team_id: str) -> dict:
        return {"team_id": team_id, "ladder": app.routing.ladder()}

    @api.get("/crews/{team_id}/routing/explain")
    def routing_explain(team_id: str, capability: str = Query(""), kind: str = Query(""),
                        surface: str = Query("")) -> dict:
        return app.routing.explain(team_id, capability=capability, kind=kind, surface=surface)

    @api.get("/crews/{team_id}/routing/gaps")
    def routing_gaps(team_id: str) -> dict:
        return app.routing.gaps(team_id)

    @api.get("/crews/{team_id}/rooms")
    def rooms_overview(team_id: str, recent: int = Query(5, ge=0, le=50)) -> dict:
        return overview(app.store, team_id, recent=recent)

    @api.get("/crews/{team_id}/rooms/plan")
    def rooms_plan(team_id: str) -> dict:
        return app.rooms.plan(team_id)

    @api.post("/crews/{team_id}/rooms/reconcile")
    def rooms_reconcile(team_id: str) -> dict:
        return app.rooms.reconcile(team_id)

    @api.get("/channels/{channel_id}/relay-roster")
    def channel_relay_roster(channel_id: str) -> dict:
        return app.rooms.relay_roster(channel_id)

    @api.post("/channels/{channel_id}/tasks")
    def channel_task(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        title = data.pop("title", "")
        return app.channels.create_task(channel_id, title, by=data.pop("by", None), **data)


    # ---- comms: rooms whose members are agents, over a signed log ------
    @api.get("/comms/rooms/{channel_id}")
    def comms_room(channel_id: str) -> dict:
        return {
            "room": app.channels.get(channel_id),
            "stats": app.comms.stats(channel_id),
            "members": app.comms.members(channel_id),
            "bridges": app.comms.bridges(channel_id),
        }

    @api.get("/comms/rooms/{channel_id}/events")
    def comms_events(
        channel_id: str,
        since_seq: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        wire: bool = False,
    ) -> dict:
        """`wire=true` is the raw nip-01 shape, for a client that verifies the
        signature instead of trusting this process."""
        if wire:
            return {"events": app.comms.read_json(channel_id, since_seq=since_seq, limit=limit)}
        return {"events": app.comms.read(channel_id, since_seq=since_seq, limit=limit)}

    @api.post("/comms/rooms/{channel_id}/messages")
    def comms_say(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.comms.say(
            channel_id,
            data.get("body", ""),
            author_id=data.get("author_id") or data.get("agent_id"),
            task_id=data.get("task_id"),
        )

    @api.post("/comms/rooms/{channel_id}/members")
    def comms_join(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        member_id = data.get("member_id") or data.get("agent_id")
        if not member_id:
            raise ValidationError("member_id is required")
        return app.comms.add_member(
            channel_id, member_id, kind=data.get("kind", "agent"),
            role=data.get("role", "member"),
        )

    @api.delete("/comms/rooms/{channel_id}/members/{member_id}")
    def comms_leave(channel_id: str, member_id: str, by: str | None = None) -> dict:
        return app.comms.remove_member(channel_id, member_id, by=by)

    @api.post("/comms/rooms/{channel_id}/bridges")
    def comms_bridge(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.comms.register_bridge(
            channel_id, data.get("transport", ""), data.get("config") or {}
        )

    @api.post("/comms/rooms/{channel_id}/sync")
    def comms_sync(channel_id: str, payload: dict | None = Body(default=None)) -> dict:
        data = body(payload) if payload else {}
        return app.comms.sync(channel_id, data.get("transport"))

    @api.post("/comms/rooms/{channel_id}/subscriptions")
    def comms_subscribe(channel_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.comms.subscribe(
            data.get("name", ""), channel_id, from_start=bool(data.get("from_start"))
        )

    @api.get("/comms/subscriptions/{name}")
    def comms_poll(name: str, limit: int = Query(50, ge=1, le=200), advance: bool = True) -> dict:
        return app.comms.poll(name, limit=limit, advance=advance)

    @api.get("/comms/agents/{agent_id}/identity")
    def comms_identity(agent_id: str) -> dict:
        return app.comms.identity(agent_id)

    @api.post("/comms/agents/{agent_id}/heartbeat")
    def comms_heartbeat(agent_id: str) -> dict:
        return app.comms.heartbeat(agent_id)

    @api.get("/comms/events/{event_id}/verify")
    def comms_verify(event_id: str) -> dict:
        return app.comms.verify(event_id)

    @api.post("/comms/ingest")
    def comms_ingest(payload: dict = Body(...)) -> dict:
        """the inbound half of a bridge: a signed event, verified before it is
        stored, so a bridge cannot forge an author."""
        return app.comms.ingest(Event.from_dict(body(payload)))

    # ---- departments: the org chart -----------------------------------
    @api.post("/crews/{team_id}/departments")
    def create_department(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.departments.create(
            team_id=team_id,
            name=data.get("name", ""),
            coordinator_agent_id=data.get("coordinator_agent_id"),
            parent_id=data.get("parent_id"),
            purpose=data.get("purpose", ""),
            members=data.get("members") or [],
        )

    @api.get("/crews/{team_id}/departments")
    def list_departments(team_id: str) -> dict:
        return {"departments": app.departments.list(team_id)}

    @api.get("/crews/{team_id}/org-chart")
    def org_chart(team_id: str) -> dict:
        return app.departments.tree(team_id)

    @api.patch("/departments/{department_id}")
    def update_department(department_id: str, payload: dict = Body(...)) -> dict:
        return app.departments.update(department_id, **body(payload))

    @api.post("/departments/{department_id}/members")
    def add_department_member(department_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        if not data.get("agent_id"):
            raise ValidationError("agent_id is required")
        return app.departments.add_member(department_id, data["agent_id"])

    @api.post("/tasks/{task_id}/route")
    def route_task(task_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.departments.route(task_id, data.get("department_id"))

    @api.post("/agents/{agent_id}/escalate")
    def escalate(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.departments.escalate(
            agent_id, data.get("body", ""), task_id=data.get("task_id")
        )

    # ---- pov: the workspace as one agent sees it ----------------------
    @api.get("/agents/{agent_id}/pov")
    def agent_pov(agent_id: str, days: int = Query(14, ge=1, le=120)) -> dict:
        return app.pov.view(agent_id, days=days)

    @api.get("/agents/{agent_id}/board")
    def agent_board(agent_id: str) -> dict:
        return app.pov.board(agent_id)

    @api.get("/agents/{agent_id}/calendar")
    def agent_calendar(agent_id: str, days: int = Query(14, ge=1, le=120)) -> dict:
        return app.pov.calendar(agent_id, days=days)

    @api.post("/agents/{agent_id}/calendar")
    def add_calendar_event(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.pov.add_event(
            agent_id,
            data.get("title", ""),
            data.get("starts_at"),
            ends_at=data.get("ends_at"),
            kind=data.get("kind", "block"),
            ref_id=data.get("ref_id", ""),
        )

    @api.delete("/agents/{agent_id}/calendar/{event_id}")
    def delete_calendar_event(agent_id: str, event_id: str) -> dict:
        return app.pov.delete_event(event_id, agent_id=agent_id)

    @api.get("/crews/{team_id}/roster")
    def roster(team_id: str) -> dict:
        return {"team_id": team_id, "agents": app.pov.roster(team_id)}

    # ---- triggers: when this happens, queue that ----------------------
    @api.post("/crews/{team_id}/triggers")
    def create_trigger(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.triggers.create(
            team_id=team_id,
            name=data.get("name", ""),
            event=data.get("event", ""),
            action=data.get("action", ""),
            payload=data.get("payload") or {},
            condition=data.get("condition", ""),
            enabled=bool(data.get("enabled", True)),
        )

    @api.get("/crews/{team_id}/triggers")
    def list_triggers(team_id: str) -> dict:
        return {"triggers": app.triggers.list(team_id)}

    @api.post("/triggers/{trigger_id}/enable")
    def enable_trigger(trigger_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.triggers.set_enabled(trigger_id, bool(data.get("enabled", True)))

    @api.delete("/triggers/{trigger_id}")
    def delete_trigger(trigger_id: str) -> dict:
        return app.triggers.delete(trigger_id)

    # ---- shifts: coverage and handoffs --------------------------------
    @api.post("/crews/{team_id}/shift-plans")
    def create_shift_plan(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.shifts.create_plan(
            team_id=team_id,
            name=data.get("name", ""),
            rotation=data.get("rotation") or [],
            slot_minutes=int(data.get("slot_minutes", 240)),
            anchor_at=data.get("anchor_at"),
            mode=data.get("mode", "async"),
            channel_id=data.get("channel_id"),
            timezone=data.get("timezone", "UTC"),
            enabled=bool(data.get("enabled", True)),
        )

    @api.get("/crews/{team_id}/shift-plans")
    def list_shift_plans(team_id: str) -> dict:
        return {"plans": app.shifts.list_plans(team_id)}

    @api.get("/crews/{team_id}/coverage")
    def coverage(team_id: str) -> dict:
        return app.shifts.coverage(team_id)

    @api.patch("/shift-plans/{plan_id}")
    def update_shift_plan(plan_id: str, payload: dict = Body(...)) -> dict:
        return app.shifts.update_plan(plan_id, **body(payload))

    @api.delete("/shift-plans/{plan_id}")
    def delete_shift_plan(plan_id: str) -> dict:
        return app.shifts.delete_plan(plan_id)

    @api.get("/shift-plans/{plan_id}/coverage")
    def plan_coverage(plan_id: str) -> dict:
        return app.shifts.on_duty(plan_id)

    @api.get("/shift-plans/{plan_id}/schedule")
    def plan_schedule(plan_id: str, slots: int = Query(8, ge=1, le=96)) -> dict:
        return {"plan_id": plan_id, "slots": app.shifts.schedule(plan_id, slots=slots)}

    @api.post("/shift-plans/{plan_id}/roll")
    def roll_shift(plan_id: str) -> dict:
        return app.shifts.roll(plan_id)

    @api.get("/crews/{team_id}/handoffs")
    def list_handoffs(team_id: str, status: str | None = None,
                      limit: int = Query(50, ge=1, le=200)) -> dict:
        return {"handoffs": app.shifts.handoffs(team_id, status=status, limit=limit)}

    @api.get("/handoffs/{handoff_id}")
    def get_handoff(handoff_id: str) -> dict:
        return app.shifts.get_handoff(handoff_id)

    @api.post("/handoffs/{handoff_id}/accept")
    def accept_handoff(handoff_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.shifts.accept(handoff_id, agent_id=data.get("agent_id"), note=data.get("note", ""))

    @api.post("/handoffs/{handoff_id}/decline")
    def decline_handoff(handoff_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.shifts.decline(handoff_id, note=data.get("note", ""))

    @api.get("/agents/{agent_id}/briefing")
    def agent_briefing(agent_id: str) -> dict:
        return app.shifts.briefing(agent_id)

    # ---- provenance: the audit chain ----------------------------------
    @api.get("/agents/{agent_id}/audit")
    def agent_audit(agent_id: str, limit: int = Query(100, ge=1, le=500),
                    action: str | None = None) -> dict:
        return {"entries": app.audit.history(agent_id, limit=limit, action=action)}

    @api.get("/agents/{agent_id}/audit/verify")
    def verify_agent_audit(agent_id: str) -> dict:
        return app.audit.verify(agent_id)

    @api.get("/agents/{agent_id}/provenance")
    def agent_provenance(agent_id: str) -> dict:
        summary = app.audit.summary(agent_id)
        summary["agent"] = {
            k: app.crews.get_agent(agent_id)[k]
            for k in ("id", "name", "role", "agent_key", "scope", "skills", "tools")
        }
        return summary

    @api.get("/crews/{team_id}/audit")
    def crew_audit(team_id: str, limit: int = Query(200, ge=1, le=100000)) -> dict:
        # the same path now answers the whole bundle: the entries in crew order, and the
        # verdict for both questions. a caller that only wanted entries still finds them.
        return app.audit.export_team(team_id, limit=limit)

    @api.get("/agents/by-key/{agent_key}")
    def agent_by_key(agent_key: str) -> dict:
        return app.crews.by_key(agent_key)

    # ---- a2a read two ways --------------------------------------------
    @api.get("/crews/{team_id}/a2a/transcript")
    def a2a_transcript(team_id: str, limit: int = Query(100, ge=1, le=500),
                       include_pending: bool = True) -> dict:
        return a2a_human.transcript(
            app.a2a, app.crews, team_id, kanban=app.kanban, limit=limit,
            include_pending=include_pending,
        )

    @api.get("/a2a/threads/{thread_id}")
    def a2a_thread(thread_id: str) -> dict:
        return a2a_human.thread_view(app.a2a, app.crews, thread_id, kanban=app.kanban)

    # ---- workflows authored by agents ---------------------------------
    @api.post("/crews/{team_id}/workflows/propose")
    def propose_workflow(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.workflows.propose(
            team_id=team_id,
            name=data.get("name", ""),
            definition=data.get("definition") or {},
            agent_ids=data.get("agent_ids") or [],
            note=data.get("note", ""),
        )

    @api.post("/workflows/{workflow_id}/review")
    def review_workflow(workflow_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.workflows.review(
            workflow_id, data.get("agent_id", ""), data.get("verdict", ""),
            note=data.get("note", ""),
        )

    @api.post("/workflows/{workflow_id}/approve")
    def approve_workflow(workflow_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.workflows.approve(
            workflow_id, actor=data.get("actor", "owner"), note=data.get("note", "")
        )

    @api.post("/workflows/{workflow_id}/reject")
    def reject_workflow(workflow_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.workflows.reject(
            workflow_id, actor=data.get("actor", "owner"), note=data.get("note", "")
        )

    @api.post("/workflows/{workflow_id}/publish")
    def publish_workflow(workflow_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.workflows.publish(
            workflow_id,
            spec=data.get("spec", ""),
            kind=data.get("kind", "cron"),
            schedule_name=data.get("schedule_name"),
        )

    # ---- the served pov switcher --------------------------------------
    @api.get("/ui/pov", response_class=HTMLResponse)
    def pov_page() -> str:
        return POV_PAGE

    @api.get("/ui/isolation", response_class=HTMLResponse)
    def isolation_page() -> str:
        """the one canvas page about a failure rather than a view: two agents that
        drifted into the same profile, shown as a page and not a line in a report."""
        return ISOLATION_PAGE

    # ---- per-agent profile: nine namespaces, no shared bucket ----------
    @api.get("/agents/{agent_id}")
    def get_agent(agent_id: str) -> dict:
        agent = app.crews.get_agent(agent_id)
        agent["profile"] = app.profile.profile(agent_id)
        return agent

    @api.get("/agents/{agent_id}/profile")
    def agent_profile(agent_id: str) -> dict:
        return app.profile.profile(agent_id)

    @api.put("/agents/{agent_id}/profile/{namespace}/{key}")
    def set_profile_entry(agent_id: str, namespace: str, key: str,
                          payload: dict = Body(...)) -> dict:
        data = body(payload)
        if "value" not in data:
            raise ValidationError("body needs a 'value'")
        return app.profile.set(
            agent_id, namespace, key, data["value"], origin=data.get("origin", "agent")
        )

    @api.delete("/agents/{agent_id}/profile/{namespace}/{key}")
    def delete_profile_entry(agent_id: str, namespace: str, key: str) -> dict:
        return app.profile.delete(agent_id, namespace, key)

    @api.get("/agents/{agent_id}/effective")
    def agent_effective(agent_id: str) -> dict:
        team = app.crews.get_agent(agent_id)["team_id"]
        defaults = (app.crews.get_team(team)["orchestration"] or {}).get("agent_defaults") or {}
        return app.profile.effective(agent_id, defaults=defaults)

    @api.get("/agents/{agent_id}/consistency")
    def agent_consistency(agent_id: str) -> dict:
        return app.profile.consistent(agent_id)

    @api.get("/agents/{agent_id}/memory")
    def agent_memory(agent_id: str) -> dict:
        return app.profile.memory(agent_id)

    @api.post("/agents/{agent_id}/memory")
    def remember(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        if not data.get("key"):
            raise ValidationError("key is required")
        return app.profile.remember(
            agent_id, data["key"], data.get("value"), kind=data.get("kind", "note")
        )

    @api.delete("/agents/{agent_id}/memory/{key}")
    def forget(agent_id: str, key: str) -> dict:
        return app.profile.forget(agent_id, key)

    @api.get("/agents/{agent_id}/grants")
    def agent_grants(agent_id: str, active_only: bool = True) -> dict:
        return {"grants": app.profile.grants(agent_id, active_only=active_only)}

    @api.post("/agents/{agent_id}/grants")
    def add_grant(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.profile.grant(
            agent_id,
            kind=data.get("kind", ""),
            resource=data.get("resource", ""),
            scopes=data.get("scopes") or [],
            expires_at=data.get("expires_at"),
            granted_by=data.get("granted_by", "owner"),
        )

    @api.delete("/agents/{agent_id}/grants/{kind}/{resource}")
    def revoke_grant(agent_id: str, kind: str, resource: str) -> dict:
        return app.profile.revoke(agent_id, kind, resource)

    @api.get("/agents/{agent_id}/spawn-policy")
    def spawn_policy(agent_id: str) -> dict:
        return app.profile.spawn_policy(agent_id)

    @api.put("/agents/{agent_id}/spawn-policy")
    def set_spawn_policy(agent_id: str, payload: dict = Body(...)) -> dict:
        return app.profile.set_spawn_policy(agent_id, **body(payload))

    @api.get("/agents/{agent_id}/children")
    def agent_children(agent_id: str, include_retired: bool = False) -> dict:
        return {"children": app.profile.children(agent_id, include_retired=include_retired)}

    # ---- sidecars ------------------------------------------------------
    # a sidecar is a helper beside one card, not a junior agent below its parent, so it
    # gets its own door: it always names the card, and there is no fan-out and no lane.
    @api.post("/agents/{agent_id}/sidecars")
    def spawn_sidecar(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        if not data.get("task_id"):
            raise ValidationError("a sidecar works on one card; task_id is required")
        spawn = app.profile.spawn(
            agent_id,
            data.get("name") or "sidecar",
            role=data.get("role", ""),
            mode=data.get("mode"),
            task_id=data["task_id"],
            relation="sidecar",
            specializations=data.get("specializations"),
            persistence=data.get("persistence"),
        )
        return {**spawn, "relation": "sidecar"}

    @api.get("/agents/{agent_id}/sidecars")
    def agent_sidecars(agent_id: str, task_id: str = "") -> dict:
        return {"sidecars": app.profile.sidecars(task_id=task_id, agent_id=agent_id)}

    @api.get("/tasks/{task_id}/sidecars")
    def task_sidecars(task_id: str) -> dict:
        app.kanban.get_task(task_id)
        return {"sidecars": app.profile.sidecars(task_id=task_id)}

    # ---- what an agent was handed --------------------------------------
    # the snapshot is the run's context. it is readable after the fact because a prompt
    # nobody kept cannot answer "what was it told when it did that".
    @api.get("/agents/{agent_id}/context")
    def agent_context(agent_id: str, limit: int = 3) -> dict:
        app.crews.get_agent(agent_id)
        return {"snapshots": app.context.recent(agent_id, limit=limit),
                "needs": app.context.needs_for(agent_id),
                "budgets": dict(SLICES)}

    @api.post("/agents/{agent_id}/context/preview")
    def preview_context(agent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        snapshot = app.context.compose(
            agent_id,
            task_id=data.get("task_id", ""),
            needs=data.get("needs"),
            store=False,
        )
        return snapshot

    @api.get("/agents/{agent_id}/lineage")
    def agent_lineage(agent_id: str) -> dict:
        return {"lineage": app.profile.lineage(agent_id)}

    @api.post("/agents/{agent_id}/children/{child_agent_id}/retire")
    def retire_child(agent_id: str, child_agent_id: str,
                     payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        child = app.crews.get_agent(child_agent_id)
        if not any(c["child_agent_id"] == child["id"] for c in app.profile.children(agent_id, include_retired=True)):
            raise ValidationError("that agent is not a subagent of this one")
        return app.profile.retire(child_agent_id, reason=data.get("reason", ""))

    @api.get("/crews/{team_id}/isolation")
    def isolation_report(team_id: str) -> dict:
        return app.profile.isolation_report(team_id)

    # ---- kanban -------------------------------------------------------
    @api.post("/crews/{team_id}/tasks")
    def create_task(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.kanban.create_task(
            team_id=team_id,
            title=data.get("title", ""),
            description=data.get("description", ""),
            column=data.get("column", "backlog"),
            priority=int(data.get("priority", 0)),
            assignee_agent_id=data.get("assignee_agent_id"),
            required_skills=data.get("required_skills") or [],
            isolation=data.get("isolation", "agent"),
            payload=data.get("payload") or {},
            parent_id=data.get("parent_id"),
        )

    @api.get("/crews/{team_id}/tasks")
    def list_tasks(team_id: str, column: str | None = None) -> dict:
        return {"tasks": app.kanban.list_tasks(team_id, column)}

    @api.get("/crews/{team_id}/board")
    def board(team_id: str, include_hidden: bool = True) -> dict:
        return app.kanban.board(team_id, include_hidden=include_hidden)

    @api.get("/tasks/{task_id}")
    def get_task(task_id: str) -> dict:
        task = app.kanban.get_task(task_id)
        task["events"] = app.kanban.events(task_id)
        task["runs"] = app.runner.list_runs(task_id)
        return task

    # ---- roster --------------------------------------------------------
    # who is on the work, and what each seat is told. the crew is read, not invented, so
    # the answer is a gap a person can close rather than a wish
    @api.post("/crews/{team_id}/roster")
    def crew_roster(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        agents = []
        for agent in app.crews.list_agents(team_id):
            granted = []
            if app.context is not None:
                try:
                    granted = app.context.needs_for(agent["id"])
                except CritterTownError:
                    granted = []
            agents.append({**agent, "context": granted})
        return formation.form(data.get("signals") or {}, agents,
                              int(data.get("parts", 1)))

    @api.get("/roster/roles")
    def roster_roles() -> dict:
        return {"roles": {role: list(slices) for role, slices in formation.ROLE_SLICES.items()},
                "shapes": {shape: list(seats) for shape, seats in formation.SHAPE_SEATS.items()}}

    # ---- seats, dispatch, replenishment --------------------------------
    # the org chart's moving parts: four seat verbs and no stop, a dispatcher that answers
    # "nothing" honestly, and an objective that can ask for work.
    @api.get("/agents/{agent_id}/seat")
    def read_seat(agent_id: str) -> dict:
        return app.seats.get(agent_id)

    @api.post("/agents/{agent_id}/freeze")
    def freeze_seat(agent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.seats.freeze(agent_id, str(data.get("reason", "")),
                                ttl_days=data.get("ttl_days"))

    @api.post("/agents/{agent_id}/thaw")
    def thaw_seat(agent_id: str) -> dict:
        return app.seats.thaw(agent_id)

    @api.post("/agents/{agent_id}/burn")
    def burn_seat(agent_id: str, payload: dict = Body(...)) -> dict:
        return app.seats.burn(agent_id, str(body(payload).get("reason", "")))

    @api.post("/agents/{agent_id}/duplicate")
    def duplicate_seat(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.seats.duplicate(agent_id, str(data.get("name", "")),
                                   role=str(data.get("role", "")),
                                   skills=data.get("skills"))

    @api.post("/crews/{team_id}/seats/sweep")
    def sweep_seats(team_id: str) -> dict:
        return app.seats.sweep_idle(team_id)

    @api.post("/crews/{team_id}/dispatch/next")
    def dispatch_next(team_id: str, payload: dict = Body(default={})) -> dict:
        return app.dispatch.next(team_id, claim=bool(body(payload).get("claim", True)))

    @api.post("/crews/{team_id}/objectives")
    def create_objective(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.replenish.create(
            team_id, str(data.get("name", "")), float(data.get("baseline") or 0),
            float(data.get("target") or 0), float(data.get("deadline") or 0),
            list(data.get("kinds") or []), observed_since=data.get("observed_since"))

    @api.get("/crews/{team_id}/objectives")
    def list_objectives(team_id: str) -> dict:
        return {"objectives": app.replenish.list(team_id)}

    @api.post("/objectives/{objective_id}/measure")
    def measure_objective(objective_id: str, payload: dict = Body(...)) -> dict:
        return app.replenish.measure(objective_id, float(body(payload).get("value") or 0))

    @api.post("/crews/{team_id}/replenish")
    def replenish_work(team_id: str) -> dict:
        return app.replenish.replenish(team_id)

    # ---- projects, claims, strikes, crossings --------------------------
    # the units above a card: a project with gates, a claim with a kind, a strike with a
    # count, and a crossing with a direction and a rate.
    @api.post("/crews/{team_id}/projects")
    def create_project(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.projects.create(
            team_id, str(data.get("name", "")), list(data.get("slices") or []),
            int(data.get("unit_cost_ceiling_cents") or 0), list(data.get("kill_criteria") or []),
            objective_ref=str(data.get("objective_ref", "")),
            unit_price_cents=data.get("unit_price_cents"),
            min_margin_pct=data.get("min_margin_pct"))

    @api.get("/crews/{team_id}/projects")
    def list_projects(team_id: str, phase: str = "") -> dict:
        return {"projects": app.projects.list(team_id, phase)}

    @api.get("/projects/{project_id}")
    def read_project(project_id: str) -> dict:
        return app.projects.get(project_id)

    @api.get("/projects/{project_id}/gate")
    def project_gate(project_id: str) -> dict:
        return app.projects.evaluate(project_id)

    @api.post("/projects/{project_id}/advance")
    def advance_project(project_id: str, payload: dict = Body(default={})) -> dict:
        return app.projects.advance(project_id, body(payload).get("facts") or {})

    @api.post("/projects/{project_id}/kill")
    def kill_project(project_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.projects.kill(project_id, str(data.get("criterion", "")),
                                 str(data.get("reason", "")))

    @api.post("/crews/{team_id}/claims")
    def post_claims(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.claims.post(team_id, str(data.get("thread", "")), str(data.get("intent", "")),
                               list(data.get("claims") or []), by=str(data.get("by", "")),
                               questions=list(data.get("questions") or []))

    @api.get("/crews/{team_id}/claims/{thread}")
    def read_claims(team_id: str, thread: str) -> dict:
        return {"claims": app.claims.thread(team_id, thread),
                "synthesis": app.claims.synthesize(team_id, thread)}

    @api.get("/agents/{agent_id}/standing")
    def agent_standing(agent_id: str) -> dict:
        return app.strikes.check(agent_id)

    @api.get("/crews/{team_id}/strikes")
    def crew_strikes(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.strikes.crew(team_id)

    @api.post("/crews/{team_id}/strikes")
    def record_strike(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.strikes.record(team_id, str(data.get("agent_id", "")),
                                  str(data.get("code", "")), tool=str(data.get("tool", "")),
                                  note=str(data.get("note", "")))

    @api.post("/crews/{team_id}/strikes/{agent_id}/clear")
    def clear_strikes(team_id: str, agent_id: str, payload: dict = Body(...)) -> dict:
        return app.strikes.clear(team_id, agent_id, str(body(payload).get("by", "")))

    @api.post("/crews/{team_id}/crossings")
    def declare_crossings(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.crossings.declare(team_id, list(data.get("crossings") or []))

    @api.get("/crews/{team_id}/crossings")
    def list_crossings(team_id: str) -> dict:
        return {"crossings": app.crossings.list(team_id)}

    @api.post("/crews/{team_id}/crossings/authorize")
    def authorize_crossing(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.crossings.authorize(team_id, str(data.get("from_scope", "")),
                                       str(data.get("to_scope", "")), str(data.get("kind", "")),
                                       size_bytes=int(data.get("size_bytes") or 0))

    @api.post("/crossings/{crossing_id}/revoke")
    def revoke_crossing(crossing_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.crossings.revoke(crossing_id, str(data.get("mode", "drain")),
                                    str(data.get("by", "")))

    # ---- delegation, budget, agent kinds -------------------------------
    @api.post("/crews/{team_id}/delegations")
    def offer_handoff(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.delegation.offer(
            team_id, str(data.get("from_agent_id", "")), str(data.get("to_agent_id", "")),
            str(data.get("payload_ref", "")), str(data.get("precondition", "")),
            timeout_seconds=float(data.get("timeout_seconds", 3600)),
            task_id=str(data.get("task_id", "")), note=str(data.get("note", "")))

    @api.get("/crews/{team_id}/delegations")
    def list_handoffs(team_id: str, state: str | None = None) -> dict:
        return {"handoffs": app.delegation.list(team_id, state=state)}

    @api.post("/delegations/{handoff_id}/answer")
    def answer_handoff(handoff_id: str, payload: dict = Body(...)) -> dict:
        return app.delegation.answer(handoff_id, body(payload))

    @api.post("/crews/{team_id}/delegations/sweep")
    def sweep_handoffs(team_id: str) -> dict:
        return app.delegation.sweep(team_id)

    @api.post("/tasks/{task_id}/breakdown")
    def break_down_task(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.delegation.breakdown(task_id, data.get("parts") or [],
                                        join=str(data.get("join") or ""),
                                        quorum=data.get("quorum"),
                                        project_id=str(data.get("project_id") or ""))

    @api.post("/crews/{team_id}/budget/reserve")
    def reserve_budget(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.budget.hold(
            team_id, float(data.get("amount_cents", 0)), task_id=str(data.get("task_id", "")),
            run_id=str(data.get("run_id", "")), agent_id=str(data.get("agent_id", "")),
            reason=str(data.get("reason", "")))

    @api.post("/budget/{reservation_id}/settle")
    def settle_budget(reservation_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.budget.settle(reservation_id, data.get("spent_cents"))

    @api.post("/budget/{reservation_id}/release")
    def release_budget(reservation_id: str, payload: dict = Body(default={})) -> dict:
        return app.budget.release(reservation_id, str(body(payload).get("reason", "")))

    @api.get("/crews/{team_id}/budget")
    def read_budget(team_id: str) -> dict:
        return app.budget.summary(team_id)

    @api.get("/agent-kinds")
    def agent_kinds() -> dict:
        from agents import archetypes

        return {"kinds": archetypes.describe()}

    # ---- convergence ---------------------------------------------------
    # a fan-out closes on a record: the partition map, the join rule and the reports.
    # the barrier is readable on purpose, because "who is missing" is the question a
    # stalled parent is asked about.
    @api.post("/tasks/{task_id}/convergence")
    def open_convergence(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.convergence.open(
            task_id,
            data.get("partitions") or {},
            list(data.get("participants") or []),
            join=data.get("join", "all"),
            quorum=data.get("quorum"),
            deadline_seconds=float(data.get("deadline_seconds", 86400)),
            parent=str(data.get("parent", "")),
        )

    @api.get("/tasks/{task_id}/convergence")
    def task_convergence(task_id: str) -> dict:
        plan = app.convergence.for_task(task_id, status="")
        return plan or {}

    @api.post("/convergences/{convergence_id}/report")
    def report_convergence(convergence_id: str, payload: dict = Body(...)) -> dict:
        return app.convergence.report(convergence_id, body(payload))

    @api.get("/convergences/{convergence_id}")
    def read_convergence(convergence_id: str) -> dict:
        return app.convergence.check(convergence_id)

    # ---- topology ------------------------------------------------------
    # which shape the work needs, from the signals the caller declares. a decision
    # table, so the same signals answer the same way on a good day and a bad one.
    @api.post("/topology")
    def choose_topology(payload: dict = Body(...)) -> dict:
        data = body(payload)
        return topology.choose(data.get("signals") or {})

    @api.get("/topology/shapes")
    def topology_shapes() -> dict:
        return {"shapes": list(topology.SHAPES),
                "implemented_by": topology.IMPLEMENTED_BY,
                "signals": {name: list(values) for name, values in topology.SIGNALS.items()}}

    # ---- evals ---------------------------------------------------------
    @api.post("/crews/{team_id}/evals")
    def create_eval(team_id: str, payload: dict = Body(...)) -> dict:
        """a grid is created before it is run, so a person can read the scenarios and
        the scorer before anything is spent."""
        data = body(payload)
        return app.evals.create(
            team_id,
            data.get("scenarios") or [],
            data.get("candidates") or [],
            data.get("scorer") or {},
            name=str(data.get("name", "")),
        )

    @api.get("/crews/{team_id}/evals")
    def list_evals(team_id: str, limit: int = 50) -> dict:
        return {"evals": app.evals.list(team_id, limit=limit)}

    @api.get("/evals/{eval_id}")
    def get_eval(eval_id: str) -> dict:
        run = app.evals.get(eval_id)
        return {**run, "cases": app.evals.cases(eval_id)}

    @api.post("/evals/{eval_id}/run")
    def run_eval(eval_id: str) -> dict:
        return app.evals.run(eval_id)

    # ---- custody -------------------------------------------------------
    # who holds a card, what it has cost, and the sweep that finds the ones nobody
    # is watching. the preview is read-only, so a person can see the report before
    # letting it move anything.
    @api.get("/crews/{team_id}/custody")
    def crew_custody(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.liveness.preview(team_id)

    @api.post("/crews/{team_id}/sweep")
    def crew_sweep(team_id: str) -> dict:
        app.crews.get_team(team_id)
        result = app.liveness.run(team_id)
        # the sweep reclaims leases; the watchdog reads output. both run here because a
        # card that is renewing its lease while writing nothing looks healthy to the
        # first and is exactly what the second exists to see.
        result["silence"] = app.silence.escalate(team_id)
        # routing runs here too: a card nobody can hold is the third way work stops without
        # saying so, and the sweep is the one place a crew looks for all three
        result["routing"] = app.routing.sweep(team_id)
        return result

    # ---- output silence -------------------------------------------------
    # a lease that renews is not evidence of work. output is, so the holder reports it
    # and the watchdog measures the gap.
    @api.post("/tasks/{task_id}/output")
    def record_output(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.silence.record_output(
            task_id, str(data.get("agent_id", "")),
            stream=str(data.get("stream", "stdout")), size=int(data.get("size") or 0))

    @api.get("/tasks/{task_id}/silence")
    def read_silence(task_id: str) -> dict:
        return app.silence.watch(task_id)

    @api.get("/crews/{team_id}/silence")
    def crew_silence(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.silence.state(team_id)

    @api.post("/tasks/{task_id}/silence/decide")
    def decide_silence(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.silence.decide(
            task_id, str(data.get("decision", "")),
            actor=str(data.get("actor", "owner")), reason=str(data.get("reason", "")),
            snoozed_until=data.get("snoozed_until"))

    @api.post("/crews/{team_id}/silence/escalate")
    def escalate_silence(team_id: str) -> dict:
        app.crews.get_team(team_id)
        return app.silence.escalate(team_id)

    @api.post("/tasks/{task_id}/replan")
    def replan_task(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.custody.replan(
            task_id, data.get("brief", ""), actor=str(data.get("actor", "owner"))
        )

    @api.get("/tasks/{task_id}/custody")
    def task_custody(task_id: str) -> dict:
        task = app.custody.task(task_id)
        return {
            "task_id": task_id,
            "held_by": app.custody.held_by(task_id),
            "lease": {"holder": task["lease_holder"], "expires": task["lease_expires"],
                      "renewals": int(task["lease_renewals"] or 0)},
            "attempts": int(task["attempts"] or 0),
            "max_attempts": int(task["max_attempts"] or 3),
            "next_action_at": task["next_action_at"],
            "claim_deadline_at": task["claim_deadline_at"],
            "violations": violations(task),
        }

    @api.post("/tasks/{task_id}/move")
    def move_task(task_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.kanban.move(
            task_id, data.get("column", ""), actor=str(data.get("actor", "owner")),
            note=data.get("note", ""), evidence=str(data.get("evidence", "")),
        )

    @api.post("/tasks/{task_id}/approve")
    def approve_task(task_id: str, payload: dict = Body(default={})) -> dict:
        """the review gate, with the reference that closes the card. the kind of work
        decides which references count, so the refusal names the scheme it wanted."""
        data = body(payload)
        return app.kanban.approve(
            task_id, actor=str(data.get("actor", "owner")), note=data.get("note", ""),
            evidence=str(data.get("evidence", "")),
        )

    @api.post("/tasks/{task_id}/assign")
    def assign_task(task_id: str, payload: dict = Body(...)) -> dict:
        return app.kanban.assign(task_id, body(payload).get("agent_id"))

    @api.post("/tasks/{task_id}/plan")
    def plan_task(task_id: str) -> dict:
        return {"subtasks": app.runner.plan(task_id)}

    @api.post("/tasks/{task_id}/dispatch")
    def dispatch_task(task_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.runner.dispatch(task_id, max_turns=int(data.get("max_turns", 6)))

    @api.get("/tasks/{task_id}/events")
    def task_events(task_id: str) -> dict:
        return {"events": app.kanban.events(task_id)}

    @api.get("/tasks/{task_id}/runs")
    def task_runs(task_id: str) -> dict:
        return {"runs": app.runner.list_runs(task_id)}

    @api.post("/crews/{team_id}/dispatch")
    def dispatch_ready(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return {
            "outcomes": app.runner.dispatch_ready(
                team_id, limit=int(data.get("limit", 10)), max_turns=int(data.get("max_turns", 6))
            )
        }

    @api.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict:
        return app.runner.get_run(run_id)

    # ---- a2a ----------------------------------------------------------
    @api.post("/a2a")
    def send_message(payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.a2a.send(
            team_id=data.get("team_id", ""),
            from_agent_id=data.get("from_agent_id", ""),
            body=data.get("body", ""),
            to_agent_id=data.get("to_agent_id"),
            task_id=data.get("task_id"),
            kind=data.get("kind", "note"),
            thread_id=data.get("thread_id"),
        )

    @api.get("/crews/{team_id}/a2a")
    def a2a_log(team_id: str, status: str | None = None, limit: int = Query(100, ge=1, le=500)) -> dict:
        return {
            "messages": app.a2a.log(team_id, status, limit),
            "stats": app.a2a.stats(team_id),
        }

    @api.get("/crews/{team_id}/a2a/review-queue")
    def review_queue(team_id: str) -> dict:
        return {"pending": app.a2a.review_queue(team_id)}

    @api.post("/a2a/{message_id}/review")
    def review_message(message_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.a2a.review(
            message_id,
            data.get("decision", ""),
            reviewer=str(data.get("reviewer", "owner")),
            note=data.get("note", ""),
        )

    @api.get("/a2a/{message_id}")
    def get_message(message_id: str) -> dict:
        return app.a2a.get(message_id)

    @api.get("/threads/{thread_id}")
    def get_thread(thread_id: str) -> dict:
        return {"messages": app.a2a.thread(thread_id)}

    # ---- workflows ----------------------------------------------------
    @api.post("/crews/{team_id}/workflows")
    def save_workflow(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.workflows.save(team_id, data.get("name", ""), data.get("definition") or {})

    @api.get("/crews/{team_id}/workflows")
    def list_workflows(team_id: str) -> dict:
        return {"workflows": app.workflows.list(team_id)}

    @api.get("/workflows/{workflow_id}")
    def get_workflow(workflow_id: str) -> dict:
        return app.workflows.get(workflow_id)

    @api.post("/workflows/{workflow_id}/run")
    def run_workflow(workflow_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.workflows.run(workflow_id, data.get("trigger") or {})

    @api.get("/workflow-runs/{run_id}")
    def get_workflow_run(run_id: str) -> dict:
        return app.workflows.get_run(run_id)

    @api.post("/workflow-runs/{run_id}/resume")
    def resume_workflow(run_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.workflows.resume(
            run_id, data.get("node_id", ""), data.get("decision", "approved"), data.get("note", "")
        )

    # ---- schedules ----------------------------------------------------
    @api.post("/crews/{team_id}/schedules")
    def create_schedule(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.scheduler.create(
            team_id=team_id,
            name=data.get("name", "schedule"),
            kind=data.get("kind", "interval"),
            spec=str(data.get("spec", "")),
            task_template=data.get("task_template") or {},
        )

    @api.get("/crews/{team_id}/schedules")
    def list_schedules(team_id: str) -> dict:
        return {"schedules": app.scheduler.list(team_id)}

    # ---- imports: an agent does not have to be born here ---------------
    @api.get("/imports/agents/formats")
    def agent_formats() -> dict:
        return {"formats": AGENT_SOURCES}

    @api.post("/crews/{team_id}/agents/import")
    def import_agent_route(team_id: str, payload: dict = Body(...)) -> dict:
        """`source` is a path, a url, the content itself, or a json object. the format
        is detected unless it is named, and `dry_run` returns the manifest."""
        data = body(payload)
        ref = data.get("source")
        if ref is None and data.get("content") is not None:
            ref = data["content"]
        if ref is None and data.get("url"):
            ref = data["url"]
        if ref is None:
            raise ValidationError("give a source, a url or content to import")
        manifest = import_agent(ref, source=data.get("format") or "",
                               agent_name=data.get("entry") or "")
        if data.get("dry_run"):
            return {"manifest": manifest.to_dict(), "imported": False}
        return adopt(app, team_id, manifest, name=data.get("name") or "")

    @api.get("/agents/{agent_id}/export")
    def export_agent_route(agent_id: str) -> dict:
        agent = app.crews.get_agent(agent_id)
        profile = app.profile.profile(agent_id) if app.profile is not None else {}
        return export_agent(agent, profile)

    # ---- sagas: a sequence with a way back ---------------------------
    @api.post("/crews/{team_id}/sagas")
    def create_saga(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        saga = app.sagas.create(team_id, data.get("name", "saga"),
                                data.get("steps") or [], context=data.get("context") or {})
        if data.get("run", True):
            app.scheduler.broker.enqueue("saga", {"saga_id": saga["id"]})
        return saga

    @api.get("/crews/{team_id}/sagas")
    def list_sagas(team_id: str, status: str = "") -> dict:
        return {"sagas": app.sagas.list(team_id, status=status)}

    @api.get("/sagas/{saga_id}")
    def get_saga(saga_id: str) -> dict:
        return app.sagas.get(saga_id)

    @api.post("/sagas/{saga_id}/run")
    def run_saga(saga_id: str) -> dict:
        saga = app.sagas.get(saga_id)
        job = app.scheduler.broker.enqueue("saga", {"saga_id": saga["id"]})
        return {"saga": saga["id"], "status": saga["status"], "job_id": job}

    @api.post("/sagas/{saga_id}/retry")
    def retry_saga(saga_id: str) -> dict:
        job = app.scheduler.broker.enqueue("saga", {"saga_id": saga_id})
        app.sagas.retry_failed(saga_id)
        return {"saga": saga_id, "job_id": job}

    @api.get("/ops")
    def list_ops() -> dict:
        return {"ops": app.ops.names(), "checks": app.checks.names()}

    # ---- polls: wait for the world -------------------------------------
    @api.post("/crews/{team_id}/polls")
    def start_poll(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.polls.start(
            team_id=team_id,
            name=data.get("name", ""),
            check=data.get("check", ""),
            check_args=data.get("check_args") or {},
            until=data.get("until") or {},
            interval=float(data.get("interval", 60)),
            max_interval=float(data.get("max_interval", 3600)),
            backoff=float(data.get("backoff", 1.5)),
            max_attempts=int(data.get("max_attempts", 20)),
            deadline=data.get("deadline"),
            on_satisfy=data.get("on_satisfy") or {},
            on_expire=data.get("on_expire") or {},
            jitter=float(data.get("jitter", 0.0)),
            first_delay=float(data.get("first_delay", 0.0)),
        )

    @api.get("/crews/{team_id}/polls")
    def list_polls(team_id: str, status: str = "") -> dict:
        return {"polls": app.polls.list(team_id, status=status)}

    @api.get("/polls/{poll_id}")
    def get_poll(poll_id: str) -> dict:
        poll = app.polls.get(poll_id)
        poll["attempts_log"] = app.polls.attempts(poll_id)
        return poll

    @api.post("/polls/{poll_id}/cancel")
    def cancel_poll(poll_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload or {})
        return app.polls.cancel(poll_id, reason=data.get("reason", "cancelled by a human"))

    # ---- a2a protocol interop -----------------------------------------
    @api.get("/agents/{agent_id}/card")
    def agent_card(agent_id: str, base_url: str = Query("http://localhost:8000")) -> dict:
        agent = app.crews.get_agent(agent_id)
        crew = app.crews.get_team(agent["team_id"])
        return a2a_spec.agent_card(crew, agent, base_url, crew["review_mode"])

    @api.post("/a2a/rpc")
    def a2a_rpc(payload: dict = Body(...)) -> dict:
        """json-rpc 2.0 binding. only the methods crittertown can honour exactly."""
        data = body(payload)
        rpc_id = data.get("id")
        method = data.get("method")
        params = data.get("params") or {}
        if data.get("jsonrpc") != "2.0" or not method:
            return a2a_spec.rpc_error(rpc_id, a2a_spec.RPC_INVALID_REQUEST, "expected a json-rpc 2.0 request")
        try:
            if method == "message/send":
                message = params.get("message") or params
                parsed = a2a_spec.message_from_json(message)
                metadata = (message.get("metadata") or {}).get("crittertown") or {}
                team_id = metadata.get("crewId") or params.get("crewId")
                if not team_id:
                    raise ValidationError("message/send needs metadata.crittertown.crewId")
                sent = app.a2a.send(
                    team_id=team_id,
                    from_agent_id=parsed["from_agent_id"],
                    body=parsed["body"],
                    to_agent_id=parsed["to_agent_id"],
                    task_id=parsed["task_id"],
                    kind=parsed["kind"],
                    thread_id=parsed["thread_id"],
                )
                result = a2a_spec.message_to_json(sent, role=a2a_spec.ROLE_USER)
                result["metadata"]["crittertown"]["accepted"] = True
                result["metadata"]["crittertown"]["reviewPending"] = sent["status"] == "pending"
                return a2a_spec.rpc_result(rpc_id, result)
            if method == "tasks/get":
                task_id = params.get("id") or params.get("taskId")
                if not task_id:
                    raise ValidationError("tasks/get needs params.id")
                task = app.kanban.get_task(task_id)
                messages = app.a2a.thread(task["id"])
                return a2a_spec.rpc_result(rpc_id, a2a_spec.task_to_json(task, messages))
            if method == "agent/getCard":
                agent_id = params.get("agentId")
                if not agent_id:
                    raise ValidationError("agent/getCard needs params.agentId")
                agent = app.crews.get_agent(agent_id)
                crew = app.crews.get_team(agent["team_id"])
                base = params.get("baseUrl") or "http://localhost:8000"
                return a2a_spec.rpc_result(
                    rpc_id, a2a_spec.agent_card(crew, agent, base, crew["review_mode"])
                )
            return a2a_spec.rpc_error(
                rpc_id, a2a_spec.RPC_METHOD_NOT_FOUND, f"method '{method}' is not supported"
            )
        except NotFound as exc:
            return a2a_spec.rpc_error(rpc_id, a2a_spec.RPC_INVALID_PARAMS, exc.message)
        except ValidationError as exc:
            return a2a_spec.rpc_error(rpc_id, a2a_spec.RPC_INVALID_PARAMS, exc.message, exc.details)

    # ---- workflow import ----------------------------------------------
    @api.post("/crews/{team_id}/workflows/import")
    def import_workflow_route(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        source = data.get("source", "")
        imported = import_workflow(source, data.get("payload"))
        saved = app.workflows.save(team_id, imported.name, imported.definition)
        return {
            "workflow": saved,
            "warnings": imported.warnings,
            "unmapped": imported.unmapped,
            "sources": sorted(SOURCES),
        }

    @api.get("/workflows/sources")
    def workflow_sources() -> dict:
        return {"sources": sorted(SOURCES)}

    @api.post("/schedules/{schedule_id}/enable")
    def enable_schedule(schedule_id: str, payload: dict = Body(default={})) -> dict:
        enabled = bool((payload or {}).get("enabled", True))
        return app.scheduler.set_enabled(schedule_id, enabled)

    # ---- the front door: an outcome in, a plan out ---------------------
    @api.post("/crews/{team_id}/ask")
    def ask_crew(team_id: str, payload: dict = Body(...),
                 idempotency_key: str = Query(default="", alias="idempotency_key")) -> dict:
        data = body(payload)
        return app.asks.ask(
            team_id,
            text=data.get("text", ""),
            mode=data.get("mode", "plan"),
            channel_id=data.get("channel_id"),
            due=data.get("due", ""),
            constraints=data.get("constraints") or {},
            actor=data.get("actor", "owner"),
            idempotency_key=idempotency_key or data.get("idempotency_key", ""),
        )

    @api.get("/crews/{team_id}/asks")
    def list_asks(team_id: str, limit: int = Query(default=20)) -> dict:
        return {"asks": app.asks.list(team_id, limit=limit)}

    @api.get("/asks/{ask_id}")
    def get_ask(ask_id: str) -> dict:
        return app.asks.get(ask_id)

    @api.post("/asks/{ask_id}/approve")
    def approve_ask(ask_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload) if payload else {}
        return app.asks.approve(ask_id, actor=data.get("actor", "owner"),
                                dispatch=bool(data.get("dispatch", True)))

    @api.post("/asks/{ask_id}/dispatch")
    def dispatch_ask(ask_id: str) -> dict:
        return app.asks.dispatch(ask_id)

    # ---- the morning brief -------------------------------------------
    @api.post("/crews/{team_id}/brief")
    def build_brief(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload) if payload else {}
        return app.brief.build(team_id, date=data.get("date"),
                               include_a2a=bool(data.get("include_a2a")),
                               store=bool(data.get("store", True)))

    @api.get("/crews/{team_id}/brief")
    def get_brief(team_id: str, date: str = Query(default="")) -> dict:
        if date:
            return app.brief.get(team_id, date)
        return app.brief.build(team_id, store=False)

    @api.get("/crews/{team_id}/briefs")
    def list_briefs(team_id: str, limit: int = Query(default=14)) -> dict:
        return {"briefs": app.brief.list(team_id, limit=limit)}

    @api.get("/agents/{agent_id}/brief")
    def agent_brief(agent_id: str, date: str = Query(default="")) -> dict:
        agent = app.crews.get_agent(agent_id)
        return app.brief.build(agent["team_id"], date=date or None, agent_id=agent_id,
                               store=False)

    # ---- approvals without a login -----------------------------------
    @api.get("/g/{token}", response_class=HTMLResponse)
    def gate_public(token: str) -> str:
        try:
            preview = app.gates.preview(token)
        except CritterTownError as exc:
            return gate_page("this approval link does not work",
                             f"<p>{exc.message}</p><p class='note'>ask whoever sent it "
                             "for a fresh link; nothing was changed.</p>")
        gate = preview["gate"]
        if preview["already"]:
            decided = gate["decided"] or "closed"
            return gate_page(
                gate["title"],
                f"<p class='done'>already {decided}. nothing else to do.</p>",
                decision=decided,
                kicker="already answered",
            )
        if not preview["usable"]:
            return gate_page(gate["title"],
                             "<p>this link has expired. the run is still parked and the "
                             "card is still in review.</p>", kicker="expired")
        decision = preview["decision"]
        verb = "approved" if decision == "approved" else (
            "rejected" if decision == "rejected" else decision)
        prompt = f"<p>{gate['prompt']}</p>" if gate.get("prompt") else ""
        return gate_page(
            gate["title"],
            f"{prompt}<form method='post' action='/g/{token}'>"
            f"<button type='submit'>{verb}</button></form>"
            "<p class='note'>one tap. no account, no login, and the link stops working "
            "after this.</p>",
            decision=decision,
            kicker=f"needs {verb}",
        )

    @api.post("/g/{token}", response_class=HTMLResponse)
    def gate_public_decide(token: str) -> str:
        try:
            outcome = app.gates.decide(token, actor="owner")
        except CritterTownError as exc:
            return gate_page("that did not go through", f"<p>{exc.message}</p>")
        gate = outcome["gate"]
        decided = outcome["decision"]
        extra = ""
        if outcome.get("already"):
            extra = "<p class='note'>it was already answered earlier.</p>"
        if outcome.get("run"):
            extra += f"<p class='note'>run is now <code>{outcome['run'].get('status')}</code>.</p>"
        return gate_page(gate["title"],
                         f"<p class='done'>{decided}. recorded, and the record says who and "
                         f"when.</p>{extra}", decision=decided, kicker="done")

    @api.get("/gates")
    def list_gates(team_id: str = Query(...), status: str = Query(default="")) -> dict:
        return {"gates": app.gates.list(team_id, status=status or None)}

    @api.get("/gates/{gate_id}")
    def get_gate(gate_id: str) -> dict:
        return app.gates.get(gate_id)

    @api.post("/gates/{gate_id}/decide")
    def decide_gate(gate_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.gates.decide(gate_id, decision=data.get("decision", ""),
                                actor=data.get("actor", "owner"),
                                note=data.get("note", ""))

    # ---- workspace connectors and per-agent access -------------------
    @api.post("/crews/{team_id}/connectors")
    def connect_workspace(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.connectors.connect(
            team_id,
            kind=data.get("kind", ""),
            name=data.get("name", ""),
            config=data.get("config") or {},
            secret_env=data.get("secret_env", ""),
            actor=data.get("actor", "owner"),
        )

    @api.get("/crews/{team_id}/connectors")
    def list_connectors(team_id: str) -> dict:
        return {"connectors": app.connectors.list(team_id),
                "kinds": sorted(ADAPTERS)}

    @api.delete("/connectors/{connector_id}")
    def disconnect(connector_id: str) -> dict:
        return app.connectors.disconnect(connector_id)

    @api.get("/connectors/{connector_id}/probe")
    def probe_connector(connector_id: str) -> dict:
        return app.connectors.probe(connector_id)

    @api.post("/connectors/{connector_id}/sync")
    def sync_connector(connector_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload) if payload else {}
        return app.connectors.sync(connector_id, limit=int(data.get("limit", 50)))

    @api.get("/connectors/{connector_id}/docs")
    def connector_docs(connector_id: str, limit: int = Query(default=50)) -> dict:
        return {"docs": app.connectors.docs(connector_id, limit=limit)}

    @api.post("/agents/{agent_id}/access")
    def grant_access(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.connectors.grant(
            agent_id,
            data.get("connector_id", ""),
            supervisor_id=data.get("supervisor_id", ""),
            expires_hours=float(data.get("expires_hours", 24)),
            scopes=data.get("scopes"),
            actor=data.get("actor", "owner"),
        )

    @api.delete("/agents/{agent_id}/access/{connector_id}")
    def revoke_access(agent_id: str, connector_id: str,
                      supervisor_id: str = Query(default=""),
                      reason: str = Query(default="")) -> dict:
        return app.connectors.revoke(agent_id, connector_id, supervisor_id=supervisor_id,
                                     reason=reason)

    @api.get("/agents/{agent_id}/access")
    def agent_access(agent_id: str) -> dict:
        agent = app.crews.get_agent(agent_id)
        return {"agent_id": agent_id,
                "grants": [g for g in app.profile.grants(agent_id)
                           if g.get("kind") == "connectors"],
                "connectors": app.connectors.list(agent["team_id"])}

    @api.get("/agents/{agent_id}/supervised-access")
    def supervised_access(agent_id: str) -> dict:
        return app.connectors.access(supervisor_id=agent_id)

    @api.get("/agents/{agent_id}/knowledge")
    def agent_knowledge(agent_id: str, q: str = Query(default=""),
                        limit: int = Query(default=10),
                        connector_id: str = Query(default="")) -> dict:
        return app.connectors.search(agent_id, q, limit=limit,
                                     connector_id=connector_id or None)

    # ---- packs: reviewed rules a crew can adopt in one call -----------
    # ---- intent: what the crew is for, above the cards -----------------
    @api.get("/crews/{team_id}/intent")
    def crew_intent(team_id: str, agent_id: str = Query(default="")) -> dict:
        """the live intent, plus any proposal waiting on a person. a proposal steers
        nothing until it is approved, which is the whole point of the two states."""
        summary = app.intent.summary(team_id, agent_id)
        summary["history"] = app.intent.history(team_id, agent_id or None)[:20]
        return summary

    @api.post("/crews/{team_id}/intent")
    def record_intent(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.intent.record(
            team_id,
            data.get("statement", ""),
            kind=data.get("kind", "direction"),
            agent_id=data.get("agent_id", ""),
            rationale=data.get("rationale", ""),
            status=data.get("status", "active"),
            actor=data.get("actor", "human"),
        )

    @api.post("/intent/{intent_id}/approve")
    def approve_intent(intent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.intent.approve(intent_id, actor=data.get("actor", "human"),
                                  edited=data.get("statement", ""))

    @api.post("/intent/{intent_id}/reject")
    def reject_intent(intent_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.intent.reject(intent_id, reason=data.get("reason", ""),
                                 actor=data.get("actor", "human"))

    # ---- routines: recurring work with a receipt -----------------------
    @api.get("/crews/{team_id}/routines")
    def list_routines(team_id: str, on: str = Query(default="")) -> dict:
        return {"team_id": team_id, "routines": app.routines.list(team_id, on=on or None),
                "summary": app.routines.summary(team_id)}

    @api.post("/crews/{team_id}/routines")
    def create_routine(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.routines.create(
            team_id,
            data.get("name", ""),
            description=data.get("description", ""),
            cadence=data.get("cadence", "daily"),
            agent_id=data.get("agent_id", ""),
            weekday=data.get("weekday", 0),
            hour=int(data.get("hour", 8)),
            steps=list(data.get("steps") or []),
            required_skills=list(data.get("required_skills") or []),
        )

    @api.post("/crews/{team_id}/routines/materialise")
    def materialise_routines(team_id: str, on: str = Query(default="")) -> dict:
        """idempotent per (routine, date): calling it twice is how an operator checks
        without being afraid of the button."""
        return app.routines.materialise(team_id, on=on or None)

    @api.post("/routines/{routine_id}/done")
    def complete_routine(routine_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.routines.complete(routine_id, on=data.get("on") or None,
                                     notes=data.get("notes", ""))

    @api.post("/routines/{routine_id}/pause")
    def pause_routine(routine_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload)
        return app.routines.pause(routine_id, status=data.get("status", "paused"))

    # ---- guardrails: the limits that answer without a person ------------
    @api.get("/crews/{team_id}/guardrails")
    def list_guardrails(team_id: str, agent_id: str | None = Query(default=None)) -> dict:
        return {"guardrails": app.guardrails.list(team_id, agent_id=agent_id),
                "refused_today": app.guardrails.summary(team_id)}

    @api.post("/crews/{team_id}/guardrails")
    def set_guardrail(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.guardrails.set(
            team_id,
            str(data.get("kind") or ""),
            data.get("value"),
            agent_id=str(data.get("agent_id") or ""),
            actor=str(data.get("actor") or "human"),
        )

    @api.delete("/guardrails/{rail_id}")
    def retire_guardrail(rail_id: str, actor: str = Query(default="human")) -> dict:
        return app.guardrails.retire(rail_id, actor=actor)

    @api.post("/crews/{team_id}/guardrails/check")
    def check_guardrails(team_id: str, payload: dict = Body(default_factory=dict)) -> dict:
        data = body(payload)
        return app.guardrails.check(
            team_id, str(data.get("action") or "dispatch"), data.get("context") or {})

    # ---- self improvement: propose, dispose, promote -------------------
    @api.get("/agents/{agent_id}/lessons")
    def list_lessons(agent_id: str, status: str = Query(default="")) -> dict:
        return {"lessons": app.lessons.list(agent_id, status=status or None)}

    @api.post("/agents/{agent_id}/lessons")
    def propose_lesson(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.lessons.propose(
            agent_id,
            str(data.get("statement") or ""),
            run_id=str(data.get("run_id") or ""),
            actor=str(data.get("actor") or "agent"),
        )

    @api.get("/crews/{team_id}/lessons/candidates")
    def lesson_candidates(team_id: str, limit: int = Query(default=10)) -> dict:
        return {"runs": app.lessons.candidates(team_id, limit=limit)}

    @api.post("/lessons/{lesson_id}/approve")
    def approve_lesson(lesson_id: str, payload: dict = Body(default_factory=dict)) -> dict:
        data = body(payload)
        return app.lessons.approve(lesson_id, statement=data.get("statement"),
                                   actor=str(data.get("actor") or "human"))

    @api.post("/lessons/{lesson_id}/reject")
    def reject_lesson(lesson_id: str, payload: dict = Body(default_factory=dict)) -> dict:
        data = body(payload)
        return app.lessons.reject(lesson_id, reason=str(data.get("reason") or ""),
                                  actor=str(data.get("actor") or "human"))

    @api.post("/lessons/{lesson_id}/promote")
    def promote_lesson(lesson_id: str, payload: dict = Body(default_factory=dict)) -> dict:
        data = body(payload)
        return app.lessons.promote(lesson_id, key=str(data.get("key") or ""),
                                   actor=str(data.get("actor") or "human"))

    # ---- the curated knowledge base ------------------------------------
    @api.get("/crews/{team_id}/knowledge")
    def search_knowledge(team_id: str, q: str = Query(default=""),
                         kind: str = Query(default=""), agent_id: str = Query(default=""),
                         limit: int = Query(default=20)) -> dict:
        return {
            "entries": app.knowledge.search(team_id, q, kind=kind, agent_id=agent_id,
                                            limit=limit),
            "stats": app.knowledge.stats(team_id),
            "kinds": list(KNOWLEDGE_KINDS),
        }

    @api.post("/crews/{team_id}/knowledge")
    def record_knowledge(team_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.knowledge.record(
            team_id,
            kind=str(data.get("kind") or ""),
            title=str(data.get("title") or ""),
            body=str(data.get("body") or ""),
            agent_id=str(data.get("agent_id") or ""),
            symptom=str(data.get("symptom") or ""),
            workaround=str(data.get("workaround") or ""),
            tags=list(data.get("tags") or []),
            source=str(data.get("source") or ""),
            actor=str(data.get("actor") or "human"),
        )

    @api.post("/knowledge/{entry_id}")
    def update_knowledge(entry_id: str, payload: dict = Body(default_factory=dict)) -> dict:
        data = body(payload)
        return app.knowledge.update(
            entry_id,
            body=data.get("body"),
            tags=data.get("tags"),
            status=data.get("status"),
            actor=str(data.get("actor") or "human"),
        )

    @api.delete("/knowledge/{entry_id}")
    def retire_knowledge(entry_id: str, actor: str = Query(default="human")) -> dict:
        return app.knowledge.retire(entry_id, actor=actor)

    @api.post("/crews/{team_id}/triggers/pack")
    def install_pack(team_id: str, payload: dict = Body(default={})) -> dict:
        data = body(payload) if payload else {}
        return app.triggers.install_pack(
            team_id,
            pack=data.get("pack", "overnight"),
            dry_run=bool(data.get("dry_run", True)),
        )

    # ---- brokered credentials, per agent -------------------------------
    @api.get("/vault")
    def vault_health() -> dict:
        return app.vault.health()

    @api.post("/agents/{agent_id}/vault")
    def grant_vault(agent_id: str, payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.vault.grant(
            agent_id,
            label=data.get("label", ""),
            token_env=data.get("token_env", ""),
            proxy_url=data.get("proxy_url", ""),
            scopes=data.get("scopes") or [],
            expires_hours=data.get("expires_hours"),
            issued_by=data.get("actor", "owner"),
        )

    @api.get("/agents/{agent_id}/vault")
    def list_vault(agent_id: str) -> dict:
        return {"grants": app.vault.list(agent_id=agent_id),
                "env": app.vault.describe_env(agent_id)}

    @api.get("/agents/{agent_id}/sandbox-env")
    def sandbox_env(agent_id: str) -> dict:
        """the env a sandbox pulls at boot, instead of receiving it at create time.

        the values are resolved from this process's environment at call time: never
        stored, never logged, and returned only to a caller that already holds the
        platform token, which is the agent's own harness. a missing token is a 409 with
        the grant named, because a sandbox that boots without its proxy is worse than one
        that fails to boot.
        """
        app.crews.get_agent(agent_id)
        return {"agent_id": agent_id, "env": app.vault.sandbox_env(agent_id)}

    @api.delete("/vault/{grant_id}")
    def revoke_vault(grant_id: str, reason: str = Query(default=""),
                     actor: str = Query(default="owner")) -> dict:
        return app.vault.revoke(grant_id, actor=actor, reason=reason)

    @api.post("/vault/egress")
    def vault_egress(payload: dict = Body(...)) -> dict:
        data = body(payload)
        return app.vault.egress_allowed(data.get("agent_id", ""), data.get("host", ""))

    return api
