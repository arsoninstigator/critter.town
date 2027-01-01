"""composition root: one object graph, built from settings.

`build_app()` is the only place services know about each other. tests build an app
with a temp db and the deterministic model; production builds one per process and
shares it across requests.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from manage import attest
from ingredients import browser as browser_layer
from comms.a2a import A2AService
from create.coordination import SqliteCoordination
from create.intake import AskService
from ingredients.credentials.credential_broker import CredentialBroker
from manage.approvals.service import GateService
from manage.knowledge.service import ConnectorService
from work.overnight.service import BriefService
from work.ops import build_checks, build_ops
from work.poll.service import PollService
from work.saga.service import SagaService
from manage.audit import AuditService
from comms.channels import ChannelService
from comms.gateway import CommsGateway
from comms.service import CommsService
from core.config import Settings
from agents.context import ContextSlicer
from agents.crews import CrewService
from manage.guardrails import GuardrailService
from manage.knowledge.base import KnowledgeBase
from manage.lessons import LessonService
from manage.mandate import MandateService
from org.departments import DepartmentService
from org.intent import IntentService
from core.db import Store, open_store
from core.errors import CritterTownError
from ingredients.projectmanagement.kanban.board import KanbanService
from agents.orchestrator import CrewRunner
from agents.pov import PovService
from agents.profile import ProfileService
from agents.runtime import AgentModel
from sandbox import ProviderRegistry, build_registry
from work.scheduler import Scheduler, Worker, make_broker
from core.services import ServiceRegistry
from work.shifts import ShiftService
from work.triggers import TriggerService
from work.routines import RoutineService
from work.workflows import WorkflowService
from work.custody import Custody
from work.liveness import Liveness
from work.wake import WakeQueue
from work.distribution import DistributionService
from work.efficiency import EfficiencyService
from work.witness import Witness
from work.lineage import Lineage
from manage.waivers import Waiver
from work.evals import EvalService
from work.convergence import ConvergenceService
from work.delegation import DelegationService
from work.budget import BudgetService
from work.dispatch import DispatchService
from work.replenish import ReplenishService
from work.heartbeat import HeartbeatService
from work.skills import SkillService
from work.templates import TemplateService
from work.holdout import HoldoutService
from work.ledger import Ledger
from work.readable import Readable
from work.phases import Phases
from work.posture import Posture
from org.axis import OrgAxis
from ingredients.relay import Rooms
from work.routing import RoutingService
from org.escalations import Escalations
from work.capacity import Capacity
from work.silence import SilenceService
from work.seats import SeatService
from work.projects import ProjectService
from work.claims import ClaimService
from work.strikes import StrikeService
from work.permeability import CrossingService


@dataclass
class App:
    settings: Settings
    store: Store
    registry: ProviderRegistry
    crews: CrewService
    kanban: KanbanService
    a2a: A2AService
    runner: CrewRunner
    services: ServiceRegistry
    workflows: WorkflowService
    channels: ChannelService
    departments: DepartmentService
    # what the crew is for, read into every run, and the recurring work that
    # leaves a receipt whether it happened or not
    intent: IntentService
    routines: RoutineService
    # the standing limits, the lessons an agent proposed, and what the crew
    # already knows
    guardrails: GuardrailService
    lessons: LessonService
    mandate: MandateService
    context: ContextSlicer
    knowledge: KnowledgeBase
    triggers: TriggerService
    pov: PovService
    audit: AuditService
    shifts: ShiftService
    profile: ProfileService
    gates: GateService
    brief: BriefService
    connectors: ConnectorService
    vault: CredentialBroker
    asks: AskService
    coordination: SqliteCoordination
    comms: CommsService
    comms_gateway: CommsGateway
    sagas: SagaService
    custody: Custody
    wakes: WakeQueue
    witness: Witness
    efficiency: EfficiencyService
    distribution: DistributionService
    lineage: Lineage
    waivers: Waiver
    liveness: Liveness
    evals: EvalService
    convergence: ConvergenceService
    delegation: DelegationService
    budget: BudgetService
    projects: ProjectService
    claims: ClaimService
    strikes: StrikeService
    crossings: CrossingService
    seats: SeatService
    dispatch: DispatchService
    replenish: ReplenishService
    silence: SilenceService
    # a worker we do not run asks here for work, and the answer is a card or a reason
    heartbeat: HeartbeatService
    # know-how an agent can carry, loaded in three stages rather than all at once
    skills: SkillService
    # a crew as a document, so one can be handed over or stood up in a call
    templates: TemplateService
    # the acceptance criteria a crew may not read, and the ledger of who tried
    holdout: HoldoutService
    ledger: Ledger
    readable: Readable
    phases: Phases
    posture: Posture
    axis: OrgAxis
    rooms: Rooms
    routing: RoutingService
    escalations: Escalations
    capacity: Capacity
    polls: PollService
    browsers: browser_layer.BrowserService
    ops: Any
    checks: Any

    def tick(self) -> dict:
        """one beat, both jobs: queue what is due, and put a handoff on the desk of
        whoever just came on shift. called by schedule beat, by the cli, and by tests."""
        enqueued = self.scheduler.tick()
        handoffs = self.roll_shifts()
        expired = self.gates.expire()
        # climb what is due and take the default of anything past its deadline
        escalated = [self.escalations.tick(row["id"]) for row in
                     self.store.query("select distinct team_id as id from escalations "
                                      "where state = 'open'")]
        return {"enqueued": enqueued, "handoffs": [h["id"] for h in handoffs],
                "gates_expired": expired,
                "escalations_defaulted": sum(len(e["defaulted"]) for e in escalated)}

    def roll_shifts(self) -> list[dict]:
        rolled = []
        for row in self.store.query("select id from shift_plans where enabled = 1 order by created_date"):
            try:
                rolled.append(self.shifts.roll(row["id"]))
            except CritterTownError as exc:
                rolled.append({"plan_id": row["id"], "error": str(exc)})
        return rolled
    scheduler: Scheduler
    worker: Worker

    def counts(self) -> dict[str, int]:
        def n(table: str) -> int:
            row = self.store.one(f"select count(*) as c from {table}")
            return int(row["c"]) if row else 0

        return {
            "crews": n("teams"),
            "agents": n("agents"),
            "computers": n("computers"),
            "tasks": n("tasks"),
            "runs": n("runs"),
            "a2a_messages": n("a2a_messages"),
            "workflows": n("workflows"),
            "workflow_runs": n("workflow_runs"),
            "schedules": n("schedules"),
            "channels": n("channels"),
            "channel_messages": n("channel_messages"),
            "departments": n("departments"),
            "triggers": n("triggers"),
            "shift_plans": n("shift_plans"),
            "handoffs": n("handoffs"),
            "audit_entries": n("agent_audit"),
            "profile_entries": n("agent_profile"),
            "spawns": n("agent_spawns"),
            "asks": n("asks"),
            "gates": n("gates"),
            "briefs": n("briefs"),
            "connectors": n("connectors"),
            "knowledge_docs": n("knowledge_docs"),
            "vault_grants": n("credential_broker"),
            "comms_events": n("comms_events"),
            "comms_members": n("comms_members"),
        }


def _computer_cdp(crews: CrewService):
    """the cdp endpoint of an agent's own chrome, if its computer publishes one.

    local-browser should drive the browser that is already inside the agent's computer
    rather than start a second one beside it: one profile, one set of logins, one thing
    to close. a computer that does not publish an endpoint returns nothing, and the
    driver launches its own chromium instead.
    """

    def lookup(agent_id: str) -> str:
        computer = crews.get_computer(agent_id)
        if not computer:
            return ""
        handle = computer.get("handle") or {}
        for key in ("cdp_url", "cdp", "browser_cdp_url", "web_socket_url"):
            value = handle.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://", "ws://", "wss://")):
                return value
        return ""

    return lookup


def build_app(settings: Settings | None = None, model: AgentModel | None = None) -> App:
    settings = settings or Settings.from_env()
    # sqlite by default; `CRITTERTOWN_DB_URL` moves the same schema to postgres
    store = open_store(settings)
    registry = build_registry(settings)
    # keys are held here only when this node has custody of them; otherwise rows are
    # written unsigned and say so, rather than pretending to attest.
    signers = attest.KeyStore(store, mint=lambda: settings.comms_custody == "local")
    crews = CrewService(store, registry, keys=signers)
    kanban = KanbanService(store)
    a2a = A2AService(store)
    intent = IntentService(store, crews=crews)
    guardrails = GuardrailService(store, kanban=kanban, crews=crews)
    runner = CrewRunner(store, registry, settings, model=model, intent=intent,
                        guardrails=guardrails)
    services = ServiceRegistry(settings)
    workflows = WorkflowService(store, runner, services=services)
    routines = RoutineService(store, kanban, crews=crews)
    broker = make_broker(store, settings)
    scheduler = Scheduler(store, broker)
    worker = Worker(store, runner, workflows, broker=broker, scheduler=scheduler)

    # the event graph, wired once. services emit, the trigger engine queues, and
    # nothing has to know who listens.
    triggers = TriggerService(store, broker)
    channels = ChannelService(store, kanban)
    departments = DepartmentService(store, kanban, a2a)
    pov = PovService(store, kanban, crews, channels=channels, departments=departments,
                     scheduler=scheduler, intent=intent, routines=routines)
    audit = AuditService(store, keys=signers)
    shifts = ShiftService(store, crews, kanban, channels=channels, a2a=a2a, audit=audit)
    profile = ProfileService(store, crews=crews, audit=audit)
    crews.profile = profile
    lessons = LessonService(store, profile=profile, crews=crews, audit=audit)
    knowledge = KnowledgeBase(store, crews=crews, audit=audit)
    runner.knowledge = knowledge
    # a seat's mandate says how it works; this check says whether it names the card in
    # front of it, and records that at the moment the card is handed over
    mandate = MandateService(store, crews=crews, kanban=kanban, knowledge=knowledge,
                             audit=audit)
    runner.mandate = mandate
    pov.profile = profile
    # custody is what makes a dispatched card recoverable: the runner takes a lease,
    # and a holder that dies leaves an expiry rather than a mystery
    custody = Custody(store)
    liveness = Liveness(store, kanban)
    runner.custody = custody
    # every reason to work is recorded before it is acted on, so a wake that cannot run
    # now joins the run already on the card or waits behind a person instead of vanishing
    wakes = WakeQueue(store)
    runner.wakes = wakes
    # what a run was made from, hashed, so a card cannot close against a premise that moved
    witness = Witness(store, kanban=kanban, knowledge=knowledge)
    runner.witness = witness
    runner.audit = audit
    # a beat a card did not walk is written down, or the card does not leave review
    waivers = Waiver(store)
    kanban.waivers = waivers
    # a story owes its acceptance suite and a closed question list before it is reviewable;
    # an operational task owes only the second
    phases = Phases(store, kanban=kanban, audit=audit)
    kanban.phases = phases
    # what the crew can reach, read off its own rows, and the risks a person has accepted with a
    # date on them. a crew that states what blocks gets a refusal at dispatch
    posture = Posture(store, crews=crews, audit=audit)
    runner.posture = posture
    # the second axis of the org chart: who owns a surface, who is on loan, who may veto
    axis = OrgAxis(store, departments=departments, kanban=kanban, audit=audit)
    runner.axis = axis
    rooms = Rooms(store, channels)
    routing = RoutingService(store, kanban=kanban)
    # a decision put to a person, with the default it takes if nobody answers
    escalations = Escalations(store, departments=departments, a2a=a2a, audit=audit)
    # what a provider lets a key do, spread across the keys a crew connects. no default budget
    capacity = Capacity(store, audit=audit)
    runner.capacity = capacity
    # an eval reads the crew and the same model the runner uses, so a candidate is
    # measured against the prompt the crew would actually send
    evals = EvalService(store, crews=crews, model=runner.model)
    # a fan-out closes on a record, so the runner reports into it as lanes finish
    convergence = ConvergenceService(store, kanban=kanban)
    runner.convergence = convergence
    kanban.convergence = convergence
    # a card whose parent never landed inherits that, instead of burning an attempt on a
    # premise that does not exist yet
    lineage = Lineage(store, kanban, convergence=convergence)
    runner.lineage = lineage
    # delegation is the handoff and the breakdown: who owes the work, and which
    # parts of a split have nobody on them
    delegation = DelegationService(store, crews=crews, kanban=kanban,
                                   audit=audit, convergence=convergence)
    # the ledger the spend guardrail reads, so the limit is measured against money that
    # is spent plus money that is committed
    budget = BudgetService(store, guardrails=guardrails)
    guardrails.budget = budget
    # money per correct outcome, measured the same way over two windows, because volume is
    # the number that hides the retries
    efficiency = EfficiencyService(store, kanban=kanban, budget=budget)
    # where a card's work went, and what a rejection actually changed on it: a rejection that
    # changed nothing is a round trip that taught nobody anything
    distribution = DistributionService(store, crews=crews, kanban=kanban)
    runner.budget = budget
    # the unit above a card, the unit of discourse, the count behind a freeze, and the
    # declared doors between crews
    projects = ProjectService(store, crews=crews, kanban=kanban)
    claims = ClaimService(store, crews=crews)
    strikes = StrikeService(store, crews=crews)
    crossings = CrossingService(store, crews=crews)
    # a message to another crew is a crossing, so the wall is on the a2a path too
    a2a.crossings = crossings
    # an external agent is hired by one call: it beats, and the answer is a card or a reason
    heartbeat = HeartbeatService(store, crews=crews, custody=custody, strikes=strikes,
                                audit=audit)
    runner.strikes = strikes
    # a breakdown reads the project's slices, the parts' budget, a frozen seat and a door
    # out of the crew, so the same services answer it as answer dispatch
    seats = SeatService(store, crews=crews, kanban=kanban, audit=audit, strikes=strikes)
    dispatch = DispatchService(store, kanban=kanban, custody=custody, seats=seats, crews=crews)
    replenish = ReplenishService(store, kanban=kanban, crews=crews)
    silence = SilenceService(store, kanban=kanban, audit=audit)
    runner.silence = silence
    guardrails.strikes = strikes
    delegation.seats = seats
    delegation.projects = projects
    delegation.claims = claims
    delegation.strikes = strikes
    delegation.crossings = crossings
    # the runner asks the profile which relation an agent has, because a sidecar may not
    # be handed a card of its own
    runner.profile = profile
    profile.migrate()
    workflows.scheduler = scheduler
    workflows.audit = audit

    def emit(event: str, context: dict | None = None):
        """one fan-out point: rules queue work, the audit chain records provenance."""
        fired = triggers.fire(event, context)
        audit.record_event(event, context)
        return fired

    # browser access: local-browser drives, container-browser supplies a browser, both local.
    browsers = browser_layer.build_service(store, crews=crews, settings=settings,
                                           computer_cdp=_computer_cdp(crews))
    gates = GateService(store, audit=audit, secret=settings.gate_secret,
                        base_url=settings.public_base_url,
                        ttl_hours=settings.gate_ttl_hours, events_hook=emit)
    gates.workflows = workflows
    gates.channels = channels

    brief = BriefService(store, crews, kanban=kanban, triggers=triggers,
                         workflows=workflows, shifts=shifts, gates=gates,
                         channels=channels,
                         window_start_hour=settings.brief_window_start_hour,
                         window_end_hour=settings.brief_window_end_hour)
    # the nightly reads the project gates and the seats that have gone quiet
    brief.projects = projects
    brief.seats = seats

    connectors = ConnectorService(store, crews=crews, profile=profile, audit=audit,
                                 events_hook=emit)
    connectors.departments = departments

    asks = AskService(store, crews, kanban, runner, channels=channels,
                      departments=departments, audit=audit, events_hook=emit)
    coordination = SqliteCoordination(store)
    ops = build_ops(SimpleNamespace(kanban=kanban, channels=channels, scheduler=scheduler,
                                   store=store, a2a=a2a))
    checks = build_checks(SimpleNamespace(kanban=kanban, a2a=a2a, store=store))
    sagas = SagaService(store, ops, events_hook=emit)
    polls = PollService(store, checks, broker, events_hook=emit)
    vault = CredentialBroker(store, crews=crews, audit=audit, settings=settings)
    # one direction only: crews ask the broker for env, the broker never asks crews
    crews.vault = vault

    worker.sagas = sagas
    worker.polls = polls
    worker.brief = brief
    worker.shifts = shifts
    worker.gates = gates
    worker.channels = channels
    runner.events_hook = emit
    workflows.gates = gates
    workflows.channels = channels
    workflows.lessons = lessons

    # every run is handed a slice of the crew's working context, and the slice it was
    # handed is written down, because a prompt nobody kept is a claim about a run
    # skills: level 1 lives in the context slice, levels 2 and 3 are fetched on demand
    skills = SkillService(store, crews=crews)
    context = ContextSlicer(store, crews=crews, kanban=kanban, intent=intent,
                            knowledge=knowledge, profile=profile, a2a=a2a, skills=skills)
    # a crew as a document: export, import, and the smallest crew that can close a card
    templates = TemplateService(store, crews=crews, guardrails=guardrails, skills=skills)
    # the criteria a crew is measured on, kept where the crew cannot read them
    holdout = HoldoutService(store, crews=crews, knowledge=knowledge, lessons=lessons,
                             intent=intent, skills=skills, context=context)
    # the decisions a crew builds on, so a card can be checked against them before it is done.
    # a contradiction is computed from declared subjects, never judged from the prose
    ledger = Ledger(store, crews=crews, kanban=kanban, audit=audit)
    runner.ledger = ledger
    readable = Readable(store, kanban=kanban, guardrails=guardrails,
                        audit=audit)
    runner.readable = readable
    runner.context = context

    kanban.events_hook = emit
    channels.events_hook = emit
    departments.events_hook = emit
    a2a.events_hook = emit
    workflows.events_hook = emit
    shifts.events_hook = emit
    profile.events_hook = emit

    # comms goes last on purpose: it wraps the channel hook that is already set,
    # so a room message is signed after the audit chain has seen it
    comms = CommsService(store, settings=settings, channels=channels)
    comms_gateway = CommsGateway(comms, channels).install()
    return App(
        settings=settings,
        store=store,
        registry=registry,
        crews=crews,
        kanban=kanban,
        a2a=a2a,
        runner=runner,
        services=services,
        workflows=workflows,
        scheduler=scheduler,
        worker=worker,
        channels=channels,
        departments=departments,
        triggers=triggers,
        intent=intent,
        routines=routines,
        context=context,
        guardrails=guardrails,
        lessons=lessons,
        mandate=mandate,
        knowledge=knowledge,
        pov=pov,
        audit=audit,
        shifts=shifts,
        profile=profile,
        gates=gates,
        brief=brief,
        connectors=connectors,
        asks=asks,
        coordination=coordination,
        vault=vault,
        comms=comms,
        comms_gateway=comms_gateway,
        sagas=sagas,
        custody=custody,
        wakes=wakes,
        witness=witness,
        efficiency=efficiency,
        distribution=distribution,
        lineage=lineage,
        waivers=waivers,
        liveness=liveness,
        evals=evals,
        convergence=convergence,
        delegation=delegation,
        budget=budget,
        projects=projects,
        claims=claims,
        strikes=strikes,
        crossings=crossings,
        seats=seats,
        dispatch=dispatch,
        replenish=replenish,
        silence=silence,
        heartbeat=heartbeat,
        skills=skills,
        templates=templates,
        holdout=holdout,
        ledger=ledger,
        readable=readable,
        phases=phases,
        posture=posture,
        axis=axis,
        rooms=rooms,
        routing=routing,
        escalations=escalations,
        capacity=capacity,
        polls=polls,
        browsers=browsers,
        ops=ops,
        checks=checks,
    )
