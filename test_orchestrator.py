"""Offline tests for orchestrator.py: no game, no model. Run: python -m pytest -q"""
import asyncio
import json
import re
from pathlib import Path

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
