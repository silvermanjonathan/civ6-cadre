"""Offline tests for orchestrator.py: no game, no model. Run: python -m pytest -q"""
import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace

import chronicle
import orchestrator as o

HERE = Path(__file__).parent

UNITS_TEXT = """3 units:
  Warrior (UNIT_WARRIOR) at (10,12) — CS:20 moves 2/2 [id:65536, idx:0]
  Scout (UNIT_SCOUT) at (14,9) — CS:10 moves 3/3 [HP: 60/100] **NEEDS PROMOTION** [id:131073, idx:1]
  Builder (UNIT_BUILDER) at (11,12) — moves 2/2 charges:3 [id:196610, idx:2]
"""
OVERVIEW = "Turn 10/330 | Macedon (Alexander) | Score: 40\nGold: 120 (+6/turn) | Science: 5.0"
BLOCKED = ("Cannot end turn — resolve these blockers:\n"
           "  - Production (Pella)  ->  Use set_city_production()\n"
           "  - Units  ->  Move or skip remaining units\n")
CLASS_ROWS = "\n".join(
    [f"UNIT_FILLER_{i}|DOMAIN_LAND|FORMATION_CLASS_LAND_COMBAT|PROMOTION_CLASS_MELEE" for i in range(20)]
    + ["UNIT_WARRIOR|DOMAIN_LAND|FORMATION_CLASS_LAND_COMBAT|PROMOTION_CLASS_MELEE",
       "UNIT_SCOUT|DOMAIN_LAND|FORMATION_CLASS_LAND_COMBAT|PROMOTION_CLASS_RECON",
       "UNIT_BUILDER|DOMAIN_LAND|FORMATION_CLASS_CIVILIAN|nil", "---END---"])


class FakeGame:
    def __init__(self):
        self.tool_schemas = {t: {"description": t, "parameters": {"type": "object", "properties": {}}}
                             for t in o.KNOWN_TOOLS}
        self.calls = []
        self.end_turns = 0

    async def call(self, name, args):
        self.calls.append((name, args))
        if name == "get_game_overview":
            return OVERVIEW
        if name == "get_units":
            return UNITS_TEXT
        if name == "run_lua":
            return CLASS_ROWS
        if name == "get_pending_diplomacy":
            return "No pending diplomacy sessions."
        if name == "get_pending_trades":
            return "No pending trade deals."
        if name == "end_turn":
            self.end_turns += 1
            return BLOCKED if self.end_turns == 1 else "Turn 10 -> 11"
        return f"OK {name}"


def key_of(system):
    m = re.search(r'\{"agent": "(\w+)"', system)
    if system.startswith("You hold these posts") and m:
        return m.group(1)
    return re.search(r"# AGENT: (\w+)", system).group(1)


class FakeLLM:
    """Scripted model: each agent makes at most one tool call, then reports."""

    def __init__(self):
        self.seen = []

    async def chat(self, messages, tools):
        key = key_of(messages[0]["content"])
        brief = json.loads(messages[1]["content"].split("\n", 1)[1].split("\n\nEND-TURN")[0])
        acted = any(m["role"] == "tool" for m in messages)
        blocker = "END-TURN BLOCKER" in messages[1]["content"]
        self.seen.append((key, blocker))
        call = None if acted else self.first_call(key, brief, blocker)
        if call:
            return {"content": None, "tool_calls": [{"id": "c1", "name": call[0], "arguments": call[1]}]}
        return {"content": json.dumps(self.report(key, brief)), "tool_calls": []}

    def first_call(self, key, brief, blocker):
        if blocker and key in ("SUPPLY", "ECONOMY"):
            return ("set_city_production", {"city_id": 1, "item_type": "UNIT", "item_name": "UNIT_ARCHER"})
        if key == "DIPLO":
            return ("send_diplomatic_action", {"other_player_id": 2, "action": "DECLARE_SURPRISE_WAR"})
        if key in ("GUARD", "MILITARY"):
            return ("unit_action", {"unit_id": 65536, "action": "fortify"})
        if key == "WORKS":
            return ("unit_action", {"unit_id": 65536, "action": "move", "target_x": 1, "target_y": 1})
        return None

    def report(self, key, brief):
        if key == "COMMAND":
            approvals = [r for r in brief["open_requests_to_you"] if r["type"] == "APPROVAL"]
            return {"agent": "COMMAND", "posture": "MOBILIZE",
                    "war_plan": {"target_civ": "Sumeria", "target_player_id": 2},
                    "decisions": [{"request_id": r["id"], "verdict": "APPROVE", "reason": "test"} for r in approvals],
                    "directives": {"SUPPLY": ["Build archers."]},
                    "diary": {"strategic": "Target Sumeria.", "hypothesis": "Ur falls by turn 30."}}
        if key == "GUARD":
            return {"agent": "GUARD", "cities": [{"city": "Pella", "level": "GREEN"}],
                    "diary": {"tactical": "Warrior fortified in Pella."}}
        if key == "SUPPLY":
            return {"agent": "SUPPLY", "gold": 120, "gold_per_turn": 6,
                    "production_set": [{"city": "Pella", "item": "UNIT_ARCHER", "role": "FIELD:army_1"}],
                    "resource_gaps": [{"resource": "iron", "need": 10, "have": 0}],
                    "diary": {"tactical": "Archer queued."}}
        if key == "MILITARY":
            return {"agent": "MILITARY", "reports": {
                "GUARD": {"cities": [{"city": "Pella", "level": "RED"}], "diary": {"tactical": "Pella threatened."}},
                "INTEL": {"threat_board": [{"city": "Pella", "level": "RED"}], "diary": {"tactical": "2 warriors near Pella."}},
                "FIELD": {"army": "army_1", "ready": False, "diary": {"tactical": "No army yet."}}}}
        return {"agent": key, "diary": {"tactical": f"{key} ok."}}


def make(tmp_path, lean):
    cfg = o.Config(civ6_mcp_dir="x", model="fake", cadre_dir=str(HERE), lean_mode=lean,
                   state_path=str(tmp_path / "state.json"), log_dir=str(tmp_path / "logs"))
    specs, manual = o.load_cadre(cfg.cadre_dir)
    game, llm = FakeGame(), FakeLLM()
    return o.Orchestrator(cfg, game, llm, specs, manual, o.default_state()), game, llm


# --------------------------------------------------------------------------- parsing

def test_cadre_loads_and_uses_only_real_tools():
    specs, manual = o.load_cadre(str(HERE))
    assert set(specs) == set(o.AGENTS)
    assert sorted(manual) == list(range(1, 11))
    for spec in specs.values():
        assert spec.sections, spec.name
        assert set(spec.tools) <= o.KNOWN_TOOLS, (spec.name, set(spec.tools) - o.KNOWN_TOOLS)
        assert not set(spec.tools) & o.ORCHESTRATOR_ONLY, spec.name


def test_parse_units_and_overview():
    units = o.parse_units(UNITS_TEXT)
    assert [u["id"] for u in units] == ["65536", "131073", "196610"]
    assert units[1]["hp"] == 60 and units[1]["needs_promotion"]
    assert units[0]["xy"] == [10, 12]
    assert o.parse_turn(OVERVIEW) == 10
    assert o.parse_gold(OVERVIEW) == (120.0, 6.0)


def test_parse_blockers():
    routes = o.parse_blockers(BLOCKED)
    assert [h for h, _ in routes] == ["SUPPLY", "SKIP_UNITS"]
    assert o.parse_blockers("Cannot end turn: diplomacy encounter pending with Sumeria.")[0][0] == "DIPLO"


def test_extract_json_tolerates_fences():
    assert o.extract_json('```json\n{"agent": "X"}\n```') == {"agent": "X"}
    assert o.extract_json("no json here") is None


def test_default_roles():
    assert o.default_role("UNIT_BUILDER", {}) == "WORKS"
    assert o.default_role("UNIT_SCOUT", {}) == "INTEL"
    assert o.default_role("UNIT_QUADRIREME", {}) == "NAVY"
    assert o.default_role("UNIT_GREAT_GENERAL", {}) == "GUARD"
    assert o.default_role("UNIT_X", {"UNIT_X": ["DOMAIN_SEA", "FORMATION_CLASS_NAVAL", "PROMOTION_CLASS_NAVAL_MELEE"]}) == "NAVY"

# --------------------------------------------------------------------------- policy


def _state():
    s = o.default_state()
    s["unit_roster"] = {"1": {"role": "GUARD"}, "2": {"role": "FIELD:army_1"}, "3": {"role": "WORKS"}}
    s["treasury"] = {"gold": 200}
    s["protected_resources"] = ["RESOURCE_IRON"]
    return s


def check(key, tool, args, lean=False, state=None):
    specs, _ = o.load_cadre(str(HERE))
    members = o.members_of(key, lean)
    return o.check_call(key, members, set(o.tools_for(members, specs)), tool, args, state or _state())[0]


def test_war_is_commands_decision():
    assert check("DIPLO", "send_diplomatic_action", {"action": "DECLARE_SURPRISE_WAR"}) == "gate"
    assert check("DIPLO", "send_diplomatic_action", {"action": "DIPLOMATIC_DELEGATION"}) == "allow"
    assert check("COMMAND", "send_diplomatic_action", {"action": "DECLARE_FORMAL_WAR"}) == "allow"
    assert check("COMMAND", "send_diplomatic_action", {"action": "DECLARE_FRIENDSHIP"}) == "deny"
    assert check("COMMAND", "send_diplomatic_action", {"action": "DECLARE_FRIENDSHIP"}, lean=True) == "allow"


def test_unit_ownership_and_actions():
    assert check("GUARD", "unit_action", {"unit_id": 1, "action": "fortify"}) == "allow"
    assert check("FIELD:army_1", "unit_action", {"unit_id": 1, "action": "move"}) == "deny"
    assert check("FIELD:army_1", "unit_action", {"unit_id": 2, "action": "attack"}) == "allow"
    assert check("FIELD:army_2", "unit_action", {"unit_id": 2, "action": "attack"}) == "deny"
    assert check("MILITARY", "unit_action", {"unit_id": 2, "action": "attack"}, lean=True) == "allow"
    assert check("GUARD", "unit_action", {"unit_id": 1, "action": "delete"}) == "gate"
    assert check("WORKS", "unit_action", {"unit_id": 3, "action": "attack"}) == "deny"
    assert check("WORKS", "unit_action", {"unit_id": 99, "action": "move"}) == "deny"


def test_irreversible_city_and_trade_calls():
    assert check("OCCUPY", "city_action", {"city_id": 1, "action": "keep"}) == "allow"
    assert check("OCCUPY", "city_action", {"city_id": 1, "action": "raze"}) == "gate"
    assert check("GUARD", "city_action", {"city_id": 1, "action": "attack"}) == "allow"
    assert check("GUARD", "city_action", {"city_id": 1, "action": "keep"}) == "deny"
    assert check("DIPLO", "propose_trade", {"offer_gold": 30}) == "allow"
    assert check("DIPLO", "propose_trade", {"offer_gold": 90}) == "gate"
    assert check("DIPLO", "propose_trade", {"offer_gold": 900, "mode": "test"}) == "allow"
    assert check("DIPLO", "propose_trade", {"offer_resources": "RESOURCE_IRON"}) == "gate"
    assert check("DIPLO", "propose_trade", {"joint_war_target": 3}) == "gate"


def test_allow_war_switch():
    s = _state()
    s["turn_flags"]["allow_war"] = False
    assert check("COMMAND", "send_diplomatic_action", {"action": "DECLARE_FORMAL_WAR"}, state=s) == "deny"
    assert check("DIPLO", "send_diplomatic_action", {"action": "DENOUNCE"}, state=s) == "deny"
    assert check("DIPLO", "send_diplomatic_action", {"action": "DIPLOMATIC_DELEGATION"}, state=s) == "allow"


def test_reserved_tools():
    assert check("COMMAND", "run_lua", {"code": "x"}) == "deny"
    assert check("SUPPLY", "end_turn", {}) == "deny"
    assert check("SUPPLY", "send_diplomatic_action", {"action": "DENOUNCE"}) == "deny"
    assert check("DOCTRINE", "change_government", {"government_type": "X"}) == "gate"
    s = _state()
    s["turn_flags"]["free_gov_swap"] = True
    assert check("DOCTRINE", "change_government", {"government_type": "X"}, state=s) == "allow"

# --------------------------------------------------------------------------- full turns


def test_full_mode_turn_with_approval_and_blockers(tmp_path):
    orch, game, llm = make(tmp_path, lean=False)
    assert asyncio.run(orch.play_turn())
    s = orch.state
    names = [c[0] for c in game.calls]
    # DIPLO's war declaration was gated, then COMMAND_LATE approved it and the orchestrator executed it once.
    wars = [a for n, a in game.calls if n == "send_diplomatic_action"]
    assert wars == [{"other_player_id": 2, "action": "DECLARE_SURPRISE_WAR"}]
    req = next(r for r in s["requests"] if r.get("proposed_call"))
    assert req["status"] == "executed"
    assert s["war_plan"]["declared_on_turn"] == 10 and s["war_plan"]["target_civ"] == "Sumeria"
    # WORKS tried to move a GUARD unit: denied, never reached the game.
    assert ("unit_action", {"unit_id": 65536, "action": "move", "target_x": 1, "target_y": 1}) not in game.calls
    # Blockers: SUPPLY ran in blocker mode, leftover units skipped, second end_turn advanced.
    assert ("SUPPLY", True) in llm.seen and "skip_remaining_units" in names
    diaries = [a for n, a in game.calls if n == "end_turn"]
    assert len(diaries) == 2 and all(diaries[0][k] for k in ("tactical", "strategic", "tooling", "planning", "hypothesis"))
    assert "Target Sumeria." in diaries[0]["strategic"]
    # Roster, roles and bookkeeping.
    assert s["unit_roster"]["131073"]["role"] == "INTEL" and s["unit_roster"]["196610"]["role"] == "WORKS"
    assert s["pending_roles"][0]["role"] == "FIELD:army_1"
    assert s["protected_resources"] == ["RESOURCE_IRON"]
    assert s["posture"] == "MOBILIZE"
    assert json.loads(Path(orch.cfg.state_path).read_text())["turn"] == 10


def test_lean_mode_turn_merged_reports(tmp_path):
    orch, game, llm = make(tmp_path, lean=True)
    assert asyncio.run(orch.play_turn())
    keys = [k for k, _ in llm.seen]
    assert "MILITARY" in keys and "ECONOMY" in keys and "COMMAND" in keys
    # MILITARY's merged report flagged RED -> COMMAND ran a second time late in the turn.
    # COMMAND makes no tool call in this script, so one model call = one run: early + late.
    assert keys.count("COMMAND") == 2
    assert keys.index("COMMAND", 1) > keys.index("MILITARY")
    assert orch.state["threat_board"][0]["level"] == "RED"
    assert "FIELD:army_1" in orch.state["last_reports"]
    assert ("unit_action", {"unit_id": 65536, "action": "fortify"}) in game.calls


def test_turn_regression_is_refused(tmp_path):
    orch, game, _ = make(tmp_path, lean=True)
    orch.state["turn"] = 50
    try:
        asyncio.run(orch.play_turn())
    except RuntimeError as e:
        assert "backwards" in str(e)
    else:
        raise AssertionError("expected RuntimeError")

# --------------------------------------------------------------------------- N1: a failed get_units keeps the roster


def test_failed_get_units_keeps_roster(tmp_path):
    orch, game, _ = make(tmp_path, lean=True)
    asyncio.run(orch.refresh_roster())
    orch.state["unit_roster"]["65536"]["role"] = "FIELD:army_1"
    good = game.call
    for reply in ("ERROR: connection lost", "Error: LuaError: timeout", "No units.", ""):
        async def bad(name, args, reply=reply):
            return reply if name == "get_units" else await good(name, args)
        game.call = bad
        orch.state["turn_flags"] = {}
        asyncio.run(orch.refresh_roster())
        assert len(orch.state["unit_roster"]) == 3, reply
        assert orch.state["unit_roster"]["65536"]["role"] == "FIELD:army_1"
        assert "roster kept" in orch.state["turn_flags"]["tooling"][0]


def test_units_really_lost_still_leave_the_roster(tmp_path):
    orch, game, _ = make(tmp_path, lean=True)
    orch.state["unit_roster"] = {"7": {"role": "GUARD", "type": "UNIT_WARRIOR"}}
    asyncio.run(orch.refresh_roster())
    assert set(orch.state["unit_roster"]) == {"65536", "131073", "196610"}

# --------------------------------------------------------------------------- N2: an echoed template changes nothing

OLD_TEMPLATE = {"agent": "COMMAND", "turn": 0, "posture": "MOBILIZE",
                "war_plan": {"target_order": [], "target_civ": "", "target_player_id": 0, "capital_xy": [0, 0],
                             "staging_xy": [0, 0], "gate": {}},
                "directives": {"FIELD": [], "GUARD": []}}


def prompt_template():
    text = (HERE / "agents" / "01_COMMAND_supreme_commander.md").read_text()
    return json.loads(re.search(r"```json\n(.*?)```", text, re.S).group(1))


def test_echoed_template_leaves_a_running_war_alone(tmp_path):
    orch, _, _ = make(tmp_path, lean=True)
    s = orch.state
    s["posture"] = "CAMPAIGN"
    s["war_plan"] = {"target_civ": "Sumeria", "target_player_id": 2, "objective": "capital", "capital_xy": [31, 18],
                     "gate": {"intel": True, "war_type": "FORMAL"}, "declared_on_turn": 9, "at_war_with": 2}
    s["standing_directives"] = {"GUARD": ["Hold Pella."]}
    before = json.dumps([s["posture"], s["war_plan"], s["standing_directives"]])
    asyncio.run(orch.handle_command(prompt_template()))
    assert json.dumps([s["posture"], s["war_plan"], s["standing_directives"]]) == before


def test_war_posture_needs_a_target(tmp_path):
    orch, _, _ = make(tmp_path, lean=True)
    asyncio.run(orch.handle_command(OLD_TEMPLATE))
    assert orch.state["posture"] == "BUILD" and orch.state["war_plan"] == {}
    assert "without a target" in orch.state["turn_flags"]["tooling"][0]
    asyncio.run(orch.handle_command({"posture": "MOBILIZE", "war_plan": {"target_civ": "Sumeria"}}))
    assert orch.state["posture"] == "MOBILIZE"


def test_war_plan_and_directive_updates_still_work(tmp_path):
    orch, _, _ = make(tmp_path, lean=True)
    s = orch.state
    s["war_plan"] = {"target_civ": "Sumeria", "target_player_id": 2, "capital_xy": [31, 18],
                     "gate": {"intel": True, "force": True}, "declared_on_turn": 9}
    s["standing_directives"] = {"GUARD": ["Hold Pella."], "NAVY": ["Patrol."]}
    asyncio.run(orch.handle_command({"war_plan": {"gate": {"force": False}, "declared_on_turn": 99},
                                     "directives": {"GUARD": ["NONE"], "NAVY": ["Blockade Ur."]}}))
    assert s["war_plan"]["gate"] == {"intel": True, "force": False}
    assert s["war_plan"]["declared_on_turn"] == 9
    assert s["standing_directives"] == {"GUARD": [], "NAVY": ["Blockade Ur."]}
    # A new target does not inherit the old one's capital or readiness.
    asyncio.run(orch.handle_command({"war_plan": {"target_civ": "Sweden", "target_player_id": 3}}))
    assert s["war_plan"] == {"target_civ": "Sweden", "target_player_id": 3, "declared_on_turn": 9}

# --------------------------------------------------------------------------- N3: the conversation fits the window


def assert_well_formed(messages):
    """Every tool result answers a call in the assistant message before it."""
    ids = set()
    for m in messages:
        if m.get("tool_calls"):
            ids = {tc["id"] for tc in m["tool_calls"]}
        elif m["role"] == "tool":
            assert m["tool_call_id"] in ids


def test_long_tool_loop_stays_inside_the_context_window(tmp_path):
    orch, game, _ = make(tmp_path, lean=True)
    cfg = orch.cfg
    asyncio.run(orch.refresh_roster())
    good, sizes, first = game.call, [], []

    async def big(name, args):
        return "x" * 20000 if name == "get_cities" else await good(name, args)

    class LoopingLLM:
        async def chat(self, messages, tools):
            sizes.append(o.estimate_tokens(messages, tools))
            first.append((messages[0]["content"], messages[1]["content"]))
            assert_well_formed(messages)
            if tools is None:
                return {"content": '{"agent": "MILITARY"}', "tool_calls": []}
            if len(sizes) > 1:
                assert "x" * 1000 in messages[-1]["content"]  # the newest result stays readable
            return {"content": None, "tool_calls": [
                {"id": f"c{len(sizes)}_{i}", "name": "get_cities", "arguments": {}} for i in range(2)]}

    game.call, orch.llm = big, LoopingLLM()
    asyncio.run(orch.run_agent("MILITARY"))
    assert len(sizes) == cfg.max_steps_per_agent + 1
    assert max(sizes) <= cfg.context_tokens - cfg.max_tokens
    assert len(set(first)) == 1  # role, rules and briefing were never cut


def test_fit_context_drops_old_rounds_and_reports_failure():
    def convo(n):
        out = [{"role": "system", "content": "s" * 400}, {"role": "user", "content": "b" * 300}]
        for i in range(n):
            out += [{"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}"}]},
                    {"role": "tool", "tool_call_id": f"c{i}", "content": "r" * 3000}]
        return out
    msgs = convo(20)
    assert o.fit_context(msgs, None, 900)
    assert o.estimate_tokens(msgs, None) <= 900
    assert_well_formed(msgs)
    assert msgs[-1]["tool_call_id"] == "c19"
    assert not o.fit_context(convo(3), None, 50)

# --------------------------------------------------------------------------- N4: what lean mode does and does not check


def test_lean_mode_approvals_are_merged_but_allow_war_still_holds():
    # Accepted for the early stages (see README): COMMAND and DIPLO are one agent in lean mode.
    war = {"action": "DECLARE_SURPRISE_WAR"}
    assert check("COMMAND", "send_diplomatic_action", war, lean=True) == "allow"
    s = _state()
    s["turn_flags"]["allow_war"] = False
    assert check("COMMAND", "send_diplomatic_action", war, lean=True, state=s) == "deny"


def test_example_config_starts_with_war_off():
    cfg = o.Config.load(str(HERE / "cadre.example.toml"))
    assert cfg.lean_mode and not cfg.allow_war and cfg.context_tokens == 16384

# --------------------------------------------------------------------------- N5: deals that give away a city

DEAL = """2 pending trade deal(s):

  From: Sumeria (Gilgamesh) [player 2]
  They offer:
    + Gold (lump sum) x100
  They want:
    - City
  -> respond_to_trade(other_player_id=2, accept=True/False)

  From: Sweden (Kristina) [player 3]
  They offer:
    + City
  They want:
    - Gold (lump sum) x50
  -> respond_to_trade(other_player_id=3, accept=True/False)"""


def test_cities_wanted_by():
    assert o.cities_wanted_by(DEAL) == [2]
    assert o.cities_wanted_by(DEAL.replace("  They want:\n    - City", "  Mutual:\n    = City")) == [2]
    assert o.cities_wanted_by("No pending trade deals.") == []


def test_accepting_a_deal_that_gives_away_a_city_is_gated(tmp_path):
    orch, game, _ = make(tmp_path, lean=False)
    good = game.call

    async def call(name, args):
        return DEAL if name == "get_pending_trades" else await good(name, args)
    game.call = call

    def respond(player, accept):
        return asyncio.run(orch.execute("DIPLO", ["DIPLO"], "respond_to_trade",
                                        {"other_player_id": player, "accept": accept}))
    assert respond(2, True).startswith("BLOCKED")
    assert respond("2", "true").startswith("BLOCKED")
    assert respond(3, True).startswith("OK")
    assert respond(2, False).startswith("OK")
    readable = game.call

    async def unreadable(name, args):
        return "Error: timeout" if name == "get_pending_trades" else await readable(name, args)
    game.call = unreadable
    assert respond(3, True).startswith("DENIED")
    sent = [a for n, a in game.calls if n == "respond_to_trade"]
    assert sent == [{"other_player_id": 3, "accept": True}, {"other_player_id": 2, "accept": False}]


def test_offering_a_city_is_gated():
    assert check("DIPLO", "propose_trade", {"offer_cities": "Pella"}) == "gate"
    assert check("DIPLO", "propose_trade", {"offer_city_id": 65536}) == "gate"
    assert check("DIPLO", "propose_trade", {"offer_cities": "", "offer_gold": 30}) == "allow"
    assert check("DIPLO", "propose_trade", {"request_cities": "Ur"}) == "allow"

# --------------------------------------------------------------------------- N6: a replayed turn in the chronicle


def test_chronicle_keeps_a_replayed_turn_in_order(tmp_path):
    def run(t0, gold, done):
        evs = [{"event": "turn_start", "overview": f"Gold: {gold} (+1/turn)", "posture": "BUILD"},
               {"event": "call", "agent": "GUARD", "tool": "unit_action", "args": {}, "result": "OK"}]
        evs += [{"event": "turn_end", "advanced": True, "posture": "BUILD"}] if done else []
        return [{"t": t0 + i, "seq": i + 1, "turn": 5, **e} for i, e in enumerate(evs)]
    events = run(100, 10, False) + run(9000, 20, True)
    (tmp_path / "turn_0005.jsonl").write_text("\n".join(json.dumps(e) for e in events))
    evs = chronicle.load(tmp_path)[5]
    assert evs == events
    assert [len(r) for r in chronicle.split_runs(evs)] == [2, 3]
    m = chronicle.turn_metrics(5, evs)
    assert (m["runs"], m["seconds"], m["gold"], m["actions"], m["advanced"]) == (2, 3, 20, 2, True)
    text = "\n".join(chronicle.render_turn(5, evs, detail=True))
    assert "Played 2 times" in text and "**Run 2**" in text
    assert "Played" not in "\n".join(chronicle.render_turn(5, run(1, 1, True), detail=True))

# --------------------------------------------------------------------------- mcp SDK 1.x and 2.x


def test_server_errors_are_seen_with_either_sdk():
    text = SimpleNamespace(text="timeout")
    for field in ("isError", "is_error"):
        for flag, expected in ((True, "ERROR: timeout"), (False, "timeout")):
            async def call_tool(name, arguments, field=field, flag=flag):
                return SimpleNamespace(content=[text], **{field: flag})
            game = o.CivMCP("x")
            game.session = SimpleNamespace(call_tool=call_tool)
            assert asyncio.run(game.call("get_units", {})) == expected
