"""the served shell, held to the api it renders.

a page is the easiest thing in a repo to let rot, because nothing imports it. these
tests do the two things a page needs: it renders, and every route it calls exists.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest

from base import AppCase

from api.pages import ISOLATION_PAGE, POV_PAGE
from api.routes import create_api

ROUTE_TABLE = re.compile(r"var R = \{(.*?)\};", re.S)
ENTRY = re.compile(r'(\w+):\s*"([^"]+)"')

# the only writes the shell is allowed: a card move, a calendar block, a profile value,
# a revoked grant, closing a routine's receipt, pausing a routine, and pausing a limit.
# everything else it renders is read-only by construction.
# canvas b adds three: saving a definition, running a workflow, and answering its gate.
# they are the operator acting in their own editor, not an agent acting through the shell.
# projects add three more: advancing a phase the gate already opened, killing a project on a
# criterion it declared at inception, and clearing strikes. all three are the operator acting
# on their own board, and each one is refused by the api when the rows do not support it.
WRITES = {"moveTask", "calendar", "profileEntry", "grant", "routineDone", "routinePause",
          "materialise", "guardrail", "saveWorkflow", "workflowRun", "workflowResume",
          "advanceProject", "killProject", "clearStrikes"}


def routes_in(page: str) -> dict[str, str]:
    table = ROUTE_TABLE.search(page)
    assert table, "the page has no route table"
    return dict(ENTRY.findall(table.group(1)))


def shape(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


class PageShapeTests(unittest.TestCase):
    def test_the_shell_carries_a_route_table(self):
        routes = routes_in(POV_PAGE)
        self.assertGreaterEqual(len(routes), 12)
        self.assertIn("agents/{agent}/profile/{namespace}/{key}", routes["profileEntry"])

    def test_the_nine_namespaces_are_all_in_the_editor(self):
        namespaces = re.search(r"var NAMESPACES = \[(.*?)\];", POV_PAGE, re.S)
        names = re.findall(r'"(\w+)"', namespaces.group(1))
        self.assertEqual(
            names,
            ["skills", "scope", "memory", "instructions", "knowledge", "perms",
             "tools", "vertical", "spawn"],
        )

    def test_the_page_writes_only_where_it_is_allowed_to(self):
        methods = re.findall(r'method:\s*"(\w+)"', POV_PAGE)
        self.assertEqual(sorted(methods),
                         ["DELETE", "DELETE", "POST", "POST", "POST", "POST", "POST",
                          "POST", "POST", "POST", "POST", "POST", "POST", "POST", "PUT"])
        for name in WRITES:
            self.assertIn(name, routes_in(POV_PAGE))

    def test_the_new_views_are_in_the_shell(self):
        self.assertIn('"routines","guardrails"', POV_PAGE)

    def test_projects_and_strikes_have_a_page(self):
        self.assertIn('"projects","strikes"', POV_PAGE)
        # a project page that cannot read its gate would offer an advance that always
        # refuses, which is worse than no button
        self.assertIn("projectGate", POV_PAGE)
        self.assertIn("gate held by", POV_PAGE)
        self.assertIn("declared criterion", POV_PAGE)
        # and a strike page has to name the seat, the count and who cleared it
        self.assertIn("renderStrikes", POV_PAGE)
        self.assertIn("strike(s) freeze a seat", POV_PAGE)
        self.assertIn("who is clearing this", POV_PAGE)

    def test_the_workflow_editor_is_in_the_shell(self):
        self.assertIn('"workflows"', POV_PAGE)
        self.assertIn("renderWorkflowEditor", POV_PAGE)
        # the editor has to offer a gate's two answers, or a parked run can only be
        # resumed from curl, which is the thing the canvas exists to stop
        self.assertIn('["approved", "rejected"]', POV_PAGE)
        self.assertIn("a missed routine reads as missed", POV_PAGE)
        self.assertIn("refused today", POV_PAGE)

    def test_a_save_shows_the_value_it_stores_not_a_merge(self):
        self.assertIn("there is no merged preview", POV_PAGE)
        self.assertIn("JSON.parse(box.value)", POV_PAGE)

    def test_the_header_shows_the_key_beside_the_name(self):
        self.assertIn("agentKey", POV_PAGE)
        self.assertIn("agent_key", POV_PAGE)

    def test_isolation_is_its_own_page(self):
        self.assertIn("identical_profiles", ISOLATION_PAGE)
        self.assertIn("crews/{team}/isolation", ISOLATION_PAGE)


class PageSyntaxTests(unittest.TestCase):
    """the page is served as one big string, so a python escape becomes a real newline in
    the javascript. that is a syntax error in a string literal and it breaks the whole
    shell, which no amount of route checking would catch."""

    @unittest.skipUnless(shutil.which("node"), "node is not installed here")
    def test_the_served_pages_parse_as_javascript(self):
        for name, page in (("pov", POV_PAGE), ("isolation", ISOLATION_PAGE)):
            scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
            self.assertTrue(scripts, f"{name} has no script")
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as box:
                box.write("\n".join(scripts))
                path = box.name
            done = subprocess.run(["node", "--check", path], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0,
                             f"{name} does not parse: {done.stderr[:400]}")


class PageDataTests(AppCase):
    """the two new views read routes, so the routes have to answer with what the page draws."""

    def test_the_crew_strike_view_names_the_frozen_seat(self):
        team = self.crew("strikes")
        wren = self.agent(team["id"], "wren")
        self.agent(team["id"], "holt")
        self.app.strikes.record(team["id"], wren["id"], "guardrail_refused")
        self.app.strikes.record(team["id"], wren["id"], "guardrail_refused")
        out = self.app.strikes.crew(team["id"])
        self.assertEqual(out["frozen"], [wren["id"]])
        self.assertEqual(len(out["seats"]), 2)
        row = [s for s in out["seats"] if s["seat"] == wren["id"]][0]
        self.assertEqual(row["state"], "frozen")
        self.assertEqual(row["strikes"], 2)
        self.assertEqual(row["last_strike"]["code"], "guardrail_refused")
        # and clearing names a person, because a cleared row with no name is a shrug
        self.app.strikes.clear(team["id"], wren["id"], "owner")
        self.assertEqual(self.app.strikes.crew(team["id"])["frozen"], [])

    def test_the_project_view_reads_the_gate_it_offers(self):
        team = self.crew("projects")
        row = self.app.projects.create(
            team["id"], "sell the recipe",
            [{"slice": "recipe", "objective_ref": "obj1"}], 900,
            ["unit cost stays above the ceiling for a week"], objective_ref="obj1",
            unit_price_cents=1500, min_margin_pct=0.3)
        listed = self.app.projects.list(team["id"])
        self.assertEqual([p["id"] for p in listed], [row["id"]])
        gate = self.app.projects.evaluate(row["id"])
        self.assertIn("unmet", gate)
        self.assertTrue(gate["unmet"])


class PageRouteTests(AppCase):
    def test_every_route_in_the_shell_exists(self):
        api = create_api(self.app)
        known = {shape(getattr(route, "path", "")) for route in api.routes}
        for name, path in routes_in(POV_PAGE).items():
            self.assertIn(shape("/" + path), known, f"the shell calls {name}: /{path}")

    def test_every_route_in_the_isolation_page_exists(self):
        api = create_api(self.app)
        known = {shape(getattr(route, "path", "")) for route in api.routes}
        for name, path in routes_in(ISOLATION_PAGE).items():
            self.assertIn(shape("/" + path), known, f"the page calls {name}: /{path}")

    def test_the_pages_are_served(self):
        from fastapi.testclient import TestClient

        client = TestClient(create_api(self.app))
        pov = client.get("/ui/pov")
        self.assertEqual(pov.status_code, 200)
        self.assertIn("crittertown · pov", pov.text)
        isolation = client.get("/ui/isolation")
        self.assertEqual(isolation.status_code, 200)
        self.assertIn("crittertown · isolation", isolation.text)

    def test_the_shell_renders_a_real_crew(self):
        from fastapi.testclient import TestClient

        team = self.crew("shop")
        agent = self.agent(team["id"], "wren", role="writer", skills=["writing"])
        self.kanban.create_task(team["id"], "publish the post", column="ready",
                                assignee_agent_id=agent["id"])
        client = TestClient(create_api(self.app))
        board = client.get(f"/agents/{agent['id']}/board").json()
        self.assertEqual(board["total"], 1)
        self.assertTrue(any(c["name"] == "ready" for c in board["columns"]))
        profile = client.get(f"/agents/{agent['id']}/profile").json()
        self.assertIn("skills", profile["namespaces"])
        self.assertTrue(profile["fingerprint"])

    def test_a_namespace_write_replaces_rather_than_merges(self):
        from fastapi.testclient import TestClient

        team = self.crew("shop")
        agent = self.agent(team["id"], "wren", role="writer", skills=["writing"])
        client = TestClient(create_api(self.app))
        client.put(f"/agents/{agent['id']}/profile/instructions/voice",
                   json={"value": {"tone": "plain"}, "origin": "owner"})
        client.put(f"/agents/{agent['id']}/profile/instructions/voice",
                   json={"value": {"tone": "warm"}, "origin": "owner"})
        stored = client.get(f"/agents/{agent['id']}/profile").json()
        self.assertEqual(stored["namespaces"]["instructions"]["voice"], {"tone": "warm"})
        self.assertTrue(client.get(f"/agents/{agent['id']}/consistency").json()["ok"])


if __name__ == "__main__":
    unittest.main()


class PagePayloadTests(AppCase):
    """a route that exists is not a route whose answer the page can read."""

    def test_every_view_reads_a_key_its_endpoint_actually_sends(self):
        """the bug this exists for: the guardrails panel read {summary, limits} while the
        endpoint answered {guardrails, refused_today}, so it rendered "no limits" forever
        and the pause button, the only way to stand a limit down from here, was never on
        screen. a route check cannot see that, and neither can a person who has never had
        a limit to pause. so the keys are checked against live responses."""
        from fastapi.testclient import TestClient

        api = TestClient(create_api(self.app))
        team = self.crew()
        agent = self.agent(team["id"], "wren", role="writer")
        self.app.guardrails.set(team["id"], "open_cards", 3, actor="owner")
        self.app.kanban.create_task(team["id"], "draft", column="ready")

        contracts = {
            "guardrails": f"/crews/{team['id']}/guardrails",
            "grants": f"/agents/{agent['id']}/grants",
            "context": f"/agents/{agent['id']}/context",
            "sidecars": f"/agents/{agent['id']}/sidecars",
            "workflows": f"/crews/{team['id']}/workflows",
        }
        for name, path in contracts.items():
            payload = api.get(path).json()
            self.assertIsInstance(payload, dict, name)
            # the page has to name at least one key the endpoint sends, or it is reading
            # a shape nobody returns
            self.assertTrue(
                any(f'data.{key}' in POV_PAGE or f'{key}:' in POV_PAGE for key in payload),
                f"{name}: the page reads no key that {path} returns ({sorted(payload)})",
            )

    def test_the_guardrails_panel_reads_the_limits_the_api_sends(self):
        self.assertIn("data.guardrails", POV_PAGE)
        self.assertIn("refused_today", POV_PAGE)
        self.assertNotIn("data.limits", POV_PAGE)


if __name__ == "__main__":
    unittest.main()


class RoomsViewTests(AppCase):
    """the rooms view draws what the overview sends, run for real. a string match cannot tell that a
    view reads `room.members` while the endpoint sends `room.people`, and a view that reads a missing key
    draws the word undefined and nothing else notices. so the page's own function runs, in node, against
    a live response, with a stand in for the document that records what was drawn."""

    HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const TEAM = process.argv[4];
const ROOM = process.argv[5] || "";
const CALL = process.argv[6] || "renderRooms";
const CHANNEL = process.argv[7] ? JSON.parse(process.argv[7]) : null;
const ARG = process.argv[8] ? JSON.parse(process.argv[8]) : null;
const drawn = [];
function node(tag) {
  // the page's own el() sets text with textContent and children with appendChild, so the stand in has
  // to record those, not the attributes it was given
  const n = { tag, kids: [], textContent: "", className: "" };
  n.appendChild = (k) => { n.kids.push(k); return k; };
  n.addEventListener = () => {};
  n.setAttribute = () => {};
  return n;
}
global.document = { createElement: (t) => node(t), createTextNode: (s) => ({ text: s, kids: [] }),
  getElementById: () => node("div") };
global.window = { addEventListener() {} };
global.location = { hash: "" };
global.fetch = async (url) => {
  const hit = Object.keys(data).find((k) => url === k);
  return { ok: !!hit, status: hit ? 200 : 404, text: async () => JSON.stringify(hit ? data[hit] : { message: "no " + url }) };
};
// the page boots on load; strip that one call and keep everything it defines
const body = src.replace(/\nboot\(\);\s*$/, "\n");
eval(body + `
  (async () => {
    state.team = { id: TEAM }; if (ROOM) state.room = ROOM; if (CHANNEL) state.channel = CHANNEL;
    const view = el("div", {});
    if (ARG) await eval(CALL)(view, ARG); else await eval(CALL)(view, { team: TEAM });
    const out = [];
    (function walk(n) { if (!n) return; if (typeof n.textContent === "string" && n.textContent) out.push(n.textContent); if (n.text) out.push(n.text); (n.kids || []).forEach(walk); })(view);
    process.stdout.write(JSON.stringify(out));
  })().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
`);
"""

    def render(self, overview: dict, plan: dict, room: str = "", call: str = "renderRooms",
               extra: dict | None = None, channel: dict | None = None,
               arg: dict | None = None) -> list[str]:
        import json
        import subprocess
        import tempfile

        js = re.search(r"<script>(.*?)</script>", POV_PAGE, re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            page, payload, harness = (os.path.join(tmp, n) for n in ("page.js", "data.json", "h.js"))
            for path, body in ((page, js), (harness, self.HARNESS)):
                with open(path, "w") as handle:
                    handle.write(body)
            team = overview["team_id"]
            with open(payload, "w") as handle:
                json.dump({f"/crews/{team}/rooms": overview,
                           f"/crews/{team}/rooms/plan": plan, **(extra or {})}, handle)
            run = subprocess.run(["node", harness, page, payload, team, room, call, json.dumps(channel) if channel else "",
                                 json.dumps(arg) if arg else ""], capture_output=True, text=True,
                                 timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr[-600:])
        return json.loads(run.stdout)

    def setUp(self) -> None:
        super().setUp()
        import shutil
        if not shutil.which("node"):
            self.skipTest("node is not installed here")
        self.team = self.crew("shop")
        self.tid = self.team["id"]
        self.anne = self.agent(self.tid, "anne", role="doer")
        self.dee = self.agent(self.tid, "dee", role="doer")
        self.dept = self.app.departments.create(
            self.tid, "support", coordinator_agent_id=self.anne["id"], members=[self.dee["id"]])
        self.app.rooms.reconcile(self.tid)

    def drawn(self, scope: str = "", name: str = "") -> str:
        """what the page draws, with a room picked the way a person would pick one: by clicking it."""
        from ingredients.relay import overview
        ov = overview(self.app.store, self.tid)
        room = next((r["id"] for r in ov["rooms"]
                     if (not scope or r["scope"] == scope) and (not name or r["name"] == name)), "")
        return "\n".join(self.render(ov, self.app.rooms.plan(self.tid), room))

    def test_it_never_draws_undefined_or_null(self):
        text = self.drawn()
        self.assertNotIn("undefined", text)
        self.assertNotIn("null", text)
        self.assertNotIn("NaN", text)

    def test_it_draws_every_room_with_its_scope_and_head_count(self):
        text = self.drawn()
        self.assertIn("support", text)
        self.assertIn("department", text)
        self.assertIn("2 in", text)

    def test_it_draws_each_members_role_here_and_on_the_relay(self):
        text = self.drawn("department", "support")
        self.assertIn("lead here, admin on the relay", text)
        self.assertIn("member here, member on the relay", text)

    def test_it_says_when_the_rooms_match_the_org(self):
        self.assertIn("each one matching the org", self.drawn())

    def test_it_says_when_the_rooms_have_fallen_behind(self):
        self.app.departments.add_member(self.dept["id"], self.agent(self.tid, "eve", role="doer")["id"])
        text = self.drawn()
        self.assertIn("fallen behind the org", text)
        self.assertNotIn("each one matching the org", text)

    def test_it_draws_the_a2a_thread_of_the_selected_room(self):
        self.app.a2a.send(self.tid, self.anne["id"], "can you take the refund queue",
                          to_agent_id=self.dee["id"], kind="note")
        text = self.drawn("department", "support")
        self.assertIn("anne to dee: can you take the refund queue", text)

    def test_it_draws_the_attribution_rule_it_reads_the_thread_by(self):
        text = self.drawn()
        self.assertIn("both its sender and its recipient", text)
        self.assertIn("a message to the whole crew belongs to no room", text)

    def test_a_closed_rooms_state_is_drawn(self):
        a = self.agent(self.tid, "cy", role="reviewer")
        self.app.departments.add_member(self.dept["id"], a["id"])
        bloc = self.app.axis.form_bloc(self.tid, "launch", "ship it", [self.dept["id"],
                                       self.app.departments.create(self.tid, "code")["id"]],
                                       __import__("time").time() + 3600)
        self.app.axis.lend(bloc["id"], a["id"])
        self.app.rooms.reconcile(self.tid)
        self.app.axis.close_bloc(bloc["id"])
        self.app.rooms.reconcile(self.tid)
        self.assertIn("~ launch", self.drawn())

    def test_the_view_is_read_only(self):
        body = re.search(r"async function renderRooms.*?\n}\n", POV_PAGE, re.S).group(0)
        self.assertNotIn("method:", body)
        self.assertNotIn("reconcile\", {", body)

    def test_the_rail_groups_org_rooms_by_scope(self):
        self.assertIn('["department", "departments"]', POV_PAGE)
        self.assertIn('["bloc", "blocs"]', POV_PAGE)
        self.assertIn('["wing", "wings"]', POV_PAGE)


class RoomPaneTests(RoomsViewTests):
    """clicking a room in the rail. it used to fetch the board and print board.total, a key the board never
    sends, so every click said 0 cards and drew nothing. the pane is run in node against the live board."""

    def pane(self, channel_id: str) -> str:
        from ingredients.relay import overview
        board = self.app.channels.board(channel_id)
        chan = self.app.channels.get(channel_id)
        out = self.render(overview(self.app.store, self.tid), self.app.rooms.plan(self.tid), "",
                          call="renderRoom", channel={"id": chan["id"], "name": chan["name"]},
                          extra={f"/channels/{channel_id}/board": board})
        return "\n".join(out)

    def room(self, scope="department", name="support"):
        return next(r for r in self.app.channels.list(self.tid)
                    if r["scope"] == scope and r["name"] == name)

    def test_a_clicked_room_draws_its_name_scope_and_roster(self):
        text = self.pane(self.room()["id"])
        self.assertIn("# support", text)
        self.assertIn("department", text)
        self.assertIn("anne", text)
        self.assertIn("lead", text)

    def test_a_clicked_room_draws_its_cards_by_column(self):
        room = self.room()
        self.app.channels.create_task(room["id"], "answer the refund queue", by=self.dee["id"])
        text = self.pane(room["id"])
        self.assertIn("answer the refund queue", text)
        self.assertIn("backlog", text)
        self.assertIn("1 card on this room's board", text)

    def test_an_empty_room_says_so_instead_of_drawing_nothing(self):
        text = self.pane(self.room()["id"])
        self.assertIn("0 cards on this room's board", text)
        self.assertIn("empty", text)

    def test_it_never_draws_undefined_or_null(self):
        room = self.room()
        self.app.channels.create_task(room["id"], "a card", by=self.dee["id"])
        text = self.pane(room["id"])
        for bad in ("undefined", "null", "NaN"):
            self.assertNotIn(bad, text)

    def test_a_closed_room_says_it_is_closed_and_takes_no_cards(self):
        a = self.agent(self.tid, "cy", role="reviewer")
        self.app.departments.add_member(self.dept["id"], a["id"])
        code = self.app.departments.create(self.tid, "code")
        bloc = self.app.axis.form_bloc(self.tid, "launch", "ship it", [self.dept["id"], code["id"]],
                                       __import__("time").time() + 3600)
        self.app.axis.lend(bloc["id"], a["id"])
        self.app.rooms.reconcile(self.tid)
        self.app.axis.close_bloc(bloc["id"])
        self.app.rooms.reconcile(self.tid)
        text = self.pane(self.room("bloc", "launch")["id"])
        self.assertIn("~ launch", text)
        self.assertIn("closed, it takes no new cards", text)
        self.assertIn("nobody is in this room", text)

    def test_the_pane_offers_nothing_to_move_and_never_writes(self):
        body = re.search(r"async function renderRoom\(.*?\n}\n", POV_PAGE, re.S).group(0)
        for write in ("method:", "moveTask", "approveTask", "select", "prompt"):
            self.assertNotIn(write, body)

    def test_a_click_in_the_rail_opens_the_pane_instead_of_a_status_line(self):
        body = re.search(r"async function openChannel\(.*?\n}\n", POV_PAGE, re.S).group(0)
        code = re.sub(r"//[^\n]*", "", body)  # the comment names the old bug, the code must not read it
        self.assertIn('state.view = "room"', code)
        self.assertNotIn("board.total", code)
        self.assertNotIn("say(", code)

    def test_the_pane_has_a_view_name_and_a_dispatch(self):
        self.assertIn('"rooms","room"]', POV_PAGE)
        self.assertIn('state.view === "room") await renderRoom', POV_PAGE)


class WaitingPanelTests(RoomsViewTests):
    """the rooms page says what the crew cannot run. run in node against the live sweep, because a
    string match cannot tell that a panel reads a key the endpoint does not send."""

    def label_seats(self) -> None:
        """the crew this test set up is unlabelled, and an unlabelled seat may hold anything, so
        nothing would ever be unstaffable. naming what the seats do is what makes a legal card
        genuinely unholdable here."""
        with self.app.store.tx() as conn:
            conn.execute("update agents set skills = ? where team_id = ?", ('["code"]', self.tid))

    def gaps(self, extra_cards=0) -> dict:
        self.label_seats()
        self.agent(self.tid, "wren", role="doer", skills=["code"])
        for index in range(extra_cards):
            self.app.kanban.create_task(self.tid, "legal review " + str(index), column="ready",
                                        payload={"slice": "legal"})
        return self.app.routing.gaps(self.tid)

    def panel(self, gaps: dict) -> str:
        from ingredients.relay import overview
        out = self.render(overview(self.app.store, self.tid), self.app.rooms.plan(self.tid), "",
                          call="waitingPanel", extra={}, channel=None, arg=gaps)
        return "\n".join(out)

    def test_a_clean_crew_says_so(self):
        text = self.panel(self.gaps())
        self.assertIn("nothing in this crew is waiting on a person", text)

    def test_a_parked_card_is_named_by_its_title_and_what_it_needs(self):
        self.gaps()
        self.app.kanban.create_task(self.tid, "legal review 0", column="ready",
                                    payload={"slice": "legal"})
        self.app.routing.sweep(self.tid)
        gaps = self.app.routing.gaps(self.tid)
        text = self.panel(gaps)
        self.assertIn("parked for person", text)
        self.assertIn("legal review 0", text)
        self.assertIn("legal", text)
        self.assertIn("parked waiting on a person", text)

    def test_a_crew_with_no_live_seat_is_named_at_the_top(self):
        self.label_seats()
        with self.app.store.tx() as conn:
            conn.execute("update agents set seat_state = 'frozen' where team_id = ?", (self.tid,))
        self.app.kanban.create_task(self.tid, "a card", column="ready")
        text = self.panel(self.app.routing.gaps(self.tid))
        self.assertIn("none of them live", text)

    def test_it_never_draws_undefined_or_null(self):
        self.app.routing.sweep(self.tid)
        text = self.panel(self.app.routing.gaps(self.tid))
        for bad in ("undefined", "null", "NaN", "[object Object]"):
            self.assertNotIn(bad, text)

    def test_a_sweep_that_does_not_answer_says_so_instead_of_looking_clean(self):
        text = self.panel({"orphans": [], "clean": True, "error": "503 from the sweep"})
        self.assertIn("did not answer", text)
        self.assertIn("503", text)

    def test_the_rooms_view_fetches_the_sweep_and_draws_the_panel(self):
        body = re.search(r"async function renderRooms\(.*?\n}\n", POV_PAGE, re.S).group(0)
        self.assertIn("R.routingGaps", body)
        self.assertIn("waitingPanel(view, gaps)", body)
        self.assertIn('routingGaps: "crews/{team}/routing/gaps"', POV_PAGE)

    def test_the_panel_offers_nothing_to_click(self):
        body = re.search(r"function waitingPanel\(.*?\n}\n", POV_PAGE, re.S).group(0)
        for write in ("onclick", "method:", "button", "prompt"):
            self.assertNotIn(write, body)


if __name__ == "__main__":
    unittest.main()
