#!/usr/bin/env python3
"""
Deterministic orchestrator for the Civ VI Domination Cadre.

One game turn:
  refresh unit roster -> run agents in a fixed order -> execute COMMAND-approved calls
  -> end_turn with an assembled diary -> route end-turn blockers -> save war_state.json

Agents are LLM calls to any OpenAI-compatible endpoint (Ollama, LM Studio, llama.cpp).
Game access is the civ6-mcp server over stdio. Who may call which tool, which calls need
COMMAND's approval, and who owns each unit are enforced HERE, in code, not left to prompts.

Usage:
  python orchestrator.py --config cadre.toml --turns 5
  python orchestrator.py --config cadre.toml --dry-run    # no game, no LLM: check prompts and budgets
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

# --------------------------------------------------------------------------- constants

AGENTS = ["COMMAND", "INTEL", "FIELD", "GUARD", "NAVY", "AIR",
          "SUPPLY", "WORKS", "DOCTRINE", "DIPLO", "OCCUPY"]
POSTURES = {"BUILD", "MOBILIZE", "CAMPAIGN", "CONSOLIDATE", "DEFEND"}
WAR_POSTURES = {"MOBILIZE", "CAMPAIGN"}  # need a target

# Lean mode: merged roles for the early game (see README).
LEAN_GROUPS = {
    "COMMAND": ["COMMAND", "DIPLO"],
    "MILITARY": ["GUARD", "INTEL", "FIELD"],
    "ECONOMY": ["SUPPLY", "WORKS"],
    "DOCTRINE": ["DOCTRINE"],
    "NAVY": ["NAVY"],
    "AIR": ["AIR"],
    "OCCUPY": ["OCCUPY"],
}

KNOWN_TOOLS = {
    "get_game_overview", "get_units", "get_spies", "spy_action", "get_cities", "get_city_production",
    "get_map_area", "get_settle_advisor", "get_pathing_estimate", "get_global_settle_advisor",
    "get_builder_tasks", "get_empire_resources", "get_strategic_map", "get_diplomacy",
    "get_tech_civics", "get_pending_trades", "get_policies", "get_notifications",
    "get_pending_diplomacy", "get_governors", "appoint_governor", "assign_governor",
    "promote_governor", "get_unit_promotions", "promote_unit", "get_city_states", "send_envoy",
    "get_pantheon_beliefs", "choose_pantheon", "get_religion_beliefs", "found_religion",
    "upgrade_unit", "get_dedications", "choose_dedication", "get_trade_options",
    "respond_to_trade", "propose_trade", "propose_peace", "set_policies", "respond_to_diplomacy",
    "send_diplomatic_action", "form_alliance", "city_action", "unit_action",
    "skip_remaining_units", "set_city_production", "purchase_item", "set_research", "end_turn",
    "get_diary", "get_trade_routes", "get_trade_destinations", "get_district_advisor",
    "get_wonder_advisor", "get_purchasable_tiles", "purchase_tile", "change_government",
    "get_great_people", "get_gp_advisor", "recruit_great_person", "patronize_great_person",
    "reject_great_person", "get_world_congress", "queue_wc_votes", "get_victory_progress",
    "get_religion_spread", "set_city_focus", "dismiss_popup", "run_lua", "list_saves",
    "load_save", "load_game_save", "kill_game", "launch_game", "load_save_from_menu",
    "restart_and_load",
}

ORCHESTRATOR_ONLY = {
    "end_turn", "dismiss_popup", "skip_remaining_units", "run_lua", "list_saves", "load_save",
    "load_game_save", "load_save_from_menu", "restart_and_load", "kill_game", "launch_game",
}

# Which unit_action verbs each unit role may receive.
_COMBAT = {"move", "attack", "fortify", "heal", "alert", "sleep", "skip"}
ROLE_UNIT_ACTIONS = {
    "INTEL": {"move", "alert", "fortify", "heal", "skip", "sleep", "automate"},
    "GUARD": _COMBAT,
    "FIELD": _COMBAT,
    "NAVY": _COMBAT - {"fortify"},
    "AIR": {"move", "attack", "heal", "skip", "sleep"},
    "WORKS": {"move", "found_city", "improve", "repair", "remove_feature", "remove_improvement",
              "build_route", "trade_route", "teleport", "heal", "skip", "sleep", "activate",
              "spread_religion"},
}

DIPLO_SAFE = {"DIPLOMATIC_DELEGATION", "RESIDENT_EMBASSY", "DECLARE_FRIENDSHIP", "OPEN_BORDERS"}
WAR_ACTIONS = {"DENOUNCE", "DECLARE_SURPRISE_WAR", "DECLARE_FORMAL_WAR", "DECLARE_HOLY_WAR",
               "DECLARE_LIBERATION_WAR", "DECLARE_RECONQUEST_WAR", "DECLARE_PROTECTORATE_WAR",
               "DECLARE_COLONIAL_WAR", "DECLARE_TERRITORIAL_WAR"}

CITY_DIRECT = {"GUARD": {"attack"}, "OCCUPY": {"keep", "reject"},
               "COMMAND": {"keep", "raze", "liberate_founder", "liberate_previous"}}
CITY_GATED = {"raze", "liberate_founder", "liberate_previous"}

# end_turn blocker display names (civ6-mcp title-cases ENDTURN_BLOCKING_*) -> handler
BLOCKER_ROUTES = {
    "production": "SUPPLY", "research": "DOCTRINE", "civic": "DOCTRINE",
    "fill civic slot": "DOCTRINE", "pantheon": "DOCTRINE", "commemoration available": "DOCTRINE",
    "consider government change": "DOCTRINE", "governor appointment": "OCCUPY",
    "governor idle": "OCCUPY", "give influence token": "DIPLO", "world congress session": "DIPLO",
    "world congress look": "AUTO", "world congress special session": "AUTO",
    "units": "SKIP_UNITS", "stacked units": "GUARD", "unit promotion": "PROMOTION",
    "spy choose escape route": "AUTO",
}

UNIT_CLASS_LUA = (
    'for row in GameInfo.Units() do '
    'print(row.UnitType .. "|" .. tostring(row.Domain) .. "|" .. tostring(row.FormationClass)'
    ' .. "|" .. tostring(row.PromotionClass)) end print("---END---")'
)

PROTOCOL = """PROTOCOL
- Act only through your tools. Call only the tools you were given.
- If a tool result starts with DENIED or BLOCKED, do not repeat that call. BLOCKED means an
  approval request was filed to COMMAND for you.
- When you are done, reply with ONLY your JSON report as described under "Output":
  no prose, no code fences. Keep every string short."""

# --------------------------------------------------------------------------- config


@dataclass
class Config:
    civ6_mcp_dir: str = ""
    turns_to_play: int = 1
    base_url: str = "http://localhost:11434/v1"
    api_key: str = "ollama"
    model: str = ""
    temperature: float = 0.2
    max_tokens: int = 1500
    cadre_dir: str = "."
    state_path: str = "war_state.json"
    log_dir: str = "logs"
    game_id: str = ""              # names a per-game subfolder of log_dir; empty = log_dir itself
    snapshot_every: int = 1        # read-only world snapshot every N turns (0 = off)
    snapshot_tools: tuple = ("get_victory_progress", "get_diplomacy")
    log_briefings: bool = True     # journal each agent's briefing (large, but makes turns replayable)
    lean_mode: bool = True
    allow_war: bool = True
    max_steps_per_agent: int = 12
    max_steps_blocker: int = 6
    context_tokens: int = 16384    # the model server's context window; conversations are trimmed to fit it
    tool_result_chars: int = 5000
    tool_description_chars: int = 500

    @classmethod
    def load(cls, path: str) -> "Config":
        raw = tomllib.loads(Path(path).read_text())
        flat: dict[str, Any] = {}
        g, llm, c = raw.get("game", {}), raw.get("llm", {}), raw.get("cadre", {})
        flat.update({k: g[k] for k in ("civ6_mcp_dir", "turns_to_play") if k in g})
        flat.update({k: llm[k] for k in ("base_url", "api_key", "model", "temperature", "max_tokens") if k in llm})
        if "dir" in c:
            flat["cadre_dir"] = c["dir"]
        for k in ("state_path", "log_dir", "game_id", "snapshot_every", "log_briefings", "lean_mode", "allow_war", "max_steps_per_agent", "max_steps_blocker",
                  "context_tokens", "tool_result_chars", "tool_description_chars"):
            if k in c:
                flat[k] = c[k]
        if "snapshot_tools" in c:
            flat["snapshot_tools"] = tuple(c["snapshot_tools"])
        cfg = cls(**flat)
        base = Path(path).resolve().parent
        for attr in ("cadre_dir", "state_path", "log_dir"):
            p = Path(getattr(cfg, attr))
            if not p.is_absolute():
                setattr(cfg, attr, str(base / p))
        return cfg

# --------------------------------------------------------------------------- prompt library


@dataclass
class AgentSpec:
    name: str
    text: str
    sections: list[int]
    tools: list[str]


def load_cadre(cadre_dir: str) -> tuple[dict[str, AgentSpec], dict[int, str]]:
    root = Path(cadre_dir)
    specs: dict[str, AgentSpec] = {}
    for f in sorted((root / "agents").glob("*.md")):
        text = f.read_text()
        m = re.search(r"^# AGENT: (\w+)", text, re.M)
        if not m:
            continue
        load_line = next((ln for ln in text.splitlines() if ln.startswith("**Load:**")), "")
        sections = [int(s) for s in re.findall(r"§(\d+)", load_line)]
        tools_block = re.search(r"^## Tools\n(.*?)(?=^## )", text, re.M | re.S)
        tools = []
        if tools_block:
            for name in re.findall(r"`([a-z_]+)`", tools_block.group(1)):
                if name not in tools:
                    tools.append(name)
        specs[m.group(1)] = AgentSpec(m.group(1), text.strip(), sections, tools)
    manual = (root / "field_manual.md").read_text()
    sections: dict[int, str] = {}
    for m in re.finditer(r"^## §(\d+) .*?(?=^## §|\Z)", manual, re.M | re.S):
        sections[int(m.group(1))] = m.group(0).strip().rstrip("-").strip()
    return specs, sections


def members_of(key: str, lean: bool) -> list[str]:
    if key.startswith("FIELD:"):
        return ["FIELD"]
    if lean and key in LEAN_GROUPS:
        return LEAN_GROUPS[key]
    return [key]


def group_of(agent: str, lean: bool) -> str:
    if not lean:
        return agent
    for g, ms in LEAN_GROUPS.items():
        if agent in ms:
            return g
    return agent


def build_system_prompt(key: str, members: list[str], specs: dict[str, AgentSpec],
                        manual: dict[int, str]) -> str:
    parts = []
    if len(members) > 1:
        example = ", ".join(f'"{m}": <{m} report>' for m in members)
        parts.append(
            f"You hold these posts at once: {', '.join(members)}. Follow each post's rules for its "
            f"own units and duties. Reply with ONE JSON object: "
            f'{{"agent": "{key}", "reports": {{{example}}}}}. '
            "Where a post says it commands one army, you command all FIELD armies.")
    if key.startswith("FIELD:"):
        parts.append(f"You are the FIELD instance for {key.split(':', 1)[1]}. "
                     f"Your units have role {key}.")
    for m in members:
        parts.append(specs[m].text)
    wanted = sorted({s for m in members for s in specs[m].sections})
    parts.append("# FIELD MANUAL (your sections)\n\n" + "\n\n".join(manual[s] for s in wanted if s in manual))
    parts.append(PROTOCOL)
    return "\n\n---\n\n".join(parts)


def tools_for(members: list[str], specs: dict[str, AgentSpec]) -> list[str]:
    out: list[str] = []
    for m in members:
        for t in specs[m].tools:
            if t not in out:
                out.append(t)
    return out

# --------------------------------------------------------------------------- parsing helpers

UNIT_LINE = re.compile(
    r"^\s{2}(?P<name>.+?) \((?P<type>UNIT_[A-Z0-9_]+)\) at \((?P<x>-?\d+),(?P<y>-?\d+)\) —"
    r"(?P<rest>.*)\[id:(?P<id>\d+), idx:(?P<idx>\d+)\]\s*$")


def parse_units(text: str) -> list[dict]:
    units = []
    for line in text.splitlines():
        m = UNIT_LINE.match(line)
        if not m:
            continue
        hp = re.search(r"\[HP: (\d+)/(\d+)\]", m.group("rest"))
        units.append({"id": m.group("id"), "type": m.group("type"),
                      "xy": [int(m.group("x")), int(m.group("y"))],
                      "hp": int(hp.group(1)) if hp else 100,
                      "needs_promotion": "NEEDS PROMOTION" in m.group("rest")})
    return units


def parse_turn(overview: str) -> int | None:
    m = re.search(r"\bTurn (\d+)", overview)
    return int(m.group(1)) if m else None


def parse_gold(overview: str) -> tuple[float | None, float | None]:
    m = re.search(r"Gold: (-?\d+) \(([+-]\d+)/turn\)", overview)
    return (float(m.group(1)), float(m.group(2))) if m else (None, None)


def parse_blockers(text: str) -> list[tuple[str, str]]:
    """Return [(handler, blocker_line)] for an end_turn result that did not advance."""
    routes = []
    low = text.lower()
    if any(s in low for s in ("diplomacy encounter pending", "trade deal pending", "turn paused —",
                              "world congress fires this turn")):
        line = next((ln for ln in text.splitlines() if ln.startswith("Turn paused")), text.strip().splitlines()[0])
        routes.append(("DIPLO", line))
    m = re.match(r"End turn blocked \(turn \S+\): (.*)", text)
    for part in m.group(1).split("; ") if m else []:
        if part.startswith("Open diplomacy session"):
            routes.append(("DIPLO", part))
        elif part.startswith("Blocker: "):
            display = part.removeprefix("Blocker: ").split(" (")[0].strip().lower()
            routes.append((BLOCKER_ROUTES.get(display, "UNKNOWN"), part))
    for line in text.splitlines():
        if not line.startswith("  - "):
            continue
        display = re.split(r" \(|  ->", line[4:], maxsplit=1)[0].strip().lower()
        routes.append((BLOCKER_ROUTES.get(display, "UNKNOWN"), line.strip()))
    return routes


def classify_end_turn(result: str, turn: int) -> str:
    """What an end_turn result means: advanced | war | blocked | unknown, or a reason to stop the run:
    game_over | run_aborted | turn_regressed. Only a higher turn number counts as an advance."""
    if "GAME OVER" in result:
        return "game_over"
    if "RUN ABORTED" in result:
        return "run_aborted"
    if result.startswith("CRITICAL: Turn regressed"):
        return "turn_regressed"
    m = re.match(r"Turn \w+ -> (\d+)", result)
    if m and int(m.group(1)) > turn:
        return "advanced"
    if parse_blockers(result):
        return "blocked"
    return "war" if "WAR DECLARED by" in result else "unknown"


def war_declarers(result: str) -> list[str]:
    """Civ names from "WAR DECLARED by Sumeria (Gilgamesh), Sweden (Kristina)! ..."."""
    m = re.search(r"WAR DECLARED by (.+?)!", result)
    return [re.sub(r" \(.*", "", name).strip() for name in re.split(r", (?![^(]*\))", m.group(1))] if m else []


def parse_wars(diplomacy: str) -> dict[int, str] | None:
    """{player_id: civ} for every civ at war with us, or None if this is not a get_diplomacy listing."""
    if not re.match(r"\d+ civilizations:|No known civilizations", diplomacy):
        return None
    found = re.findall(r"^  (.+?) \(.*\*\*AT WAR\*\*.*\[player (\d+)\]", diplomacy, re.M)
    return {int(pid): civ for civ, pid in found}


def extract_json(text: str | None) -> dict | None:
    if not text:
        return None
    t = re.sub(r"```(?:json)?", "", text).strip()
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(t[start:end + 1])
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def default_role(unit_type: str, classes: dict[str, list[str]]) -> str:
    special = {"UNIT_GREAT_ADMIRAL": "NAVY", "UNIT_SPY": "INTEL", "UNIT_GREAT_GENERAL": "GUARD"}
    if unit_type in special:
        return special[unit_type]
    c = classes.get(unit_type)
    if c:
        domain, formation, promo = c
        if formation == "FORMATION_CLASS_CIVILIAN":
            return "WORKS"
        if domain == "DOMAIN_SEA":
            return "NAVY"
        if domain == "DOMAIN_AIR":
            return "AIR"
        if promo == "PROMOTION_CLASS_RECON":
            return "INTEL"
        return "GUARD"
    # Heuristic fallback when the class table is unavailable.
    t = unit_type
    if any(k in t for k in ("SETTLER", "BUILDER", "TRADER", "ENGINEER", "GREAT_", "MISSIONARY",
                            "APOSTLE", "INQUISITOR", "GURU", "ARCHAEOLOGIST", "NATURALIST", "ROCK_BAND")):
        return "WORKS"
    if any(k in t for k in ("SCOUT", "RANGER", "SKIRMISHER", "SPEC_OPS")):
        return "INTEL"
    if any(k in t for k in ("GALLEY", "QUADRIREME", "CARAVEL", "FRIGATE", "PRIVATEER", "IRONCLAD",
                            "DESTROYER", "BATTLESHIP", "SUBMARINE", "CARRIER", "CRUISER")):
        return "NAVY"
    if any(k in t for k in ("FIGHTER", "BOMBER", "BIPLANE", "JET")):
        return "AIR"
    return "GUARD"


def valid_role(role: Any) -> bool:
    """A role a unit can hold: one agent's name, or FIELD:<army>."""
    return isinstance(role, str) and ((role in ROLE_UNIT_ACTIONS and role != "FIELD")
                                      or bool(re.fullmatch(r"FIELD:\w+", role)))


def cities_wanted_by(pending_trades: str) -> list[int]:
    """Player ids whose pending deal would take a city from us."""
    return deals_with(pending_trades, "City", ("Mutual:", "They want:"))


def joint_wars_offered_by(pending_trades: str) -> list[int]:
    """Player ids whose pending deal would put us in a joint war."""
    return deals_with(pending_trades, "Joint War", ("Mutual:", "They want:", "They offer:"))


def deals_with(pending_trades: str, item: str, sides: tuple) -> list[int]:
    """Player ids whose deal in get_pending_trades text lists `item` under one of `sides`."""
    out, player, side = [], None, None
    for line in pending_trades.splitlines():
        m = re.match(r"^  From: .*\[player (\d+)\]\s*$", line)
        if m:
            player, side = int(m.group(1)), None
        elif re.match(r"^  (Mutual|They offer|They want):\s*$", line):
            side = line.strip()
        elif player is not None and side in sides and re.match(rf"^    [=+-] {item}\b", line):
            if player not in out:
                out.append(player)
    return out


def is_true(value: Any) -> bool:
    """Read a flag the way the server will: local models often send "true" as a string."""
    return value.strip().lower() in ("true", "1", "yes", "y", "on", "t") if isinstance(value, str) else bool(value)


def normalize_agent(value: Any) -> str | None:
    for token in re.split(r"[^A-Z]+", str(value).upper()):
        if token in AGENTS:
            return token
    return None

# --------------------------------------------------------------------------- context budget

SHORTENED = "\n[shortened to fit the context window; call the tool again if you need the rest]"
STUB_CHARS = 200


def estimate_tokens(messages: list[dict], tools: list[dict] | None) -> int:
    """Rough and on the high side: prose is about 4 characters per token, JSON and game data about 3."""
    total = len(json.dumps(tools)) / 3 if tools else 0
    for m in messages:
        total += len(m.get("content") or "") / (4 if m["role"] == "system" else 3) + 8
        if m.get("tool_calls"):
            total += len(json.dumps(m["tool_calls"])) / 3
    return int(total) + 1


def _shorten(message: dict, limit: int) -> None:
    text = message["content"]
    if len(text) > limit + len(SHORTENED):
        message["content"] = text.removesuffix(SHORTENED)[:limit] + SHORTENED


def fit_context(messages: list[dict], tools: list[dict] | None, budget: int) -> bool:
    """Trim `messages` in place until they fit `budget` tokens. The system prompt and briefing are never cut.

    Order: shorten old tool results, then the latest round's results, then drop the oldest rounds whole.
    Returns False if the conversation still does not fit.
    """
    def fits() -> bool:
        return estimate_tokens(messages, tools) <= budget

    if fits():
        return True
    rounds = [i for i, m in enumerate(messages) if m.get("tool_calls")]
    latest = rounds[-1] if rounds else len(messages)
    for m in messages[:latest]:
        if m["role"] == "tool":
            _shorten(m, STUB_CHARS)
            if fits():
                return True
    newest = [m for m in messages[latest:] if m["role"] == "tool"]
    if newest:
        kept = [m["content"] for m in newest]
        for m in newest:
            m["content"] = ""
        room = 3 * (budget - estimate_tokens(messages, tools)) // len(newest) - len(SHORTENED)
        for m, text in zip(newest, kept):
            m["content"] = text
            _shorten(m, max(room, STUB_CHARS))
        if fits():
            return True
    # A tool call and its results must go together, or the server rejects the conversation.
    while not fits():
        rounds = [i for i, m in enumerate(messages) if m.get("tool_calls")]
        if len(rounds) < 2:
            return False
        del messages[rounds[0]:rounds[1]]
    return True

# --------------------------------------------------------------------------- policy


def owned_roles(key: str, members: list[str]) -> set[str]:
    roles = set()
    for m in members:
        if m == "FIELD":
            roles.add(key if key.startswith("FIELD:") else "FIELD:*")
        elif m in ("INTEL", "GUARD", "NAVY", "AIR", "WORKS"):
            roles.add(m)
    return roles


def role_owned(role: str, roles: set[str]) -> bool:
    return role in roles or ("FIELD:*" in roles and role.startswith("FIELD:"))


def joint_war_target(args: dict) -> int:
    try:
        return int(args.get("joint_war_target") or 0)
    except (TypeError, ValueError):
        return 1  # unreadable: treat it as a joint war


def deal_partner_in(flag: str, args: dict, state: dict) -> bool:
    return str(args.get("other_player_id")) in map(str, state.get("turn_flags", {}).get(flag, []))


def breaks_war_switch(tool: str, args: dict, state: dict) -> bool:
    """True if this call would start or prepare a war while allow_war = false. Holds for every agent."""
    if state.get("turn_flags", {}).get("allow_war") is not False:
        return False
    if tool == "send_diplomatic_action":
        return str(args.get("action", "")).upper() in WAR_ACTIONS
    if tool == "propose_trade":
        return str(args.get("mode", "send")).lower() == "send" and joint_war_target(args) > 0
    return tool == "respond_to_trade" and is_true(args.get("accept")) \
        and deal_partner_in("joint_wars_offered_by", args, state)


WAR_SWITCHED_OFF = "war actions are switched off in this run's config (allow_war = false)."


def check_call(key: str, members: list[str], allowed: set[str], tool: str, args: dict,
               state: dict) -> tuple[str, str]:
    """Return ("allow" | "gate" | "deny", reason)."""
    if tool in ORCHESTRATOR_ONLY:
        return "deny", f"{tool} is reserved for the orchestrator."
    if tool not in allowed:
        return "deny", f"{tool} is not one of your tools."
    if breaks_war_switch(tool, args, state):
        return "deny", WAR_SWITCHED_OFF
    if tool in ("unit_action", "promote_unit"):
        uid = str(args.get("unit_id", ""))
        entry = state["unit_roster"].get(uid)
        if entry is None:
            return "deny", f"unit {uid} is not in the roster; new units are assigned next turn."
        if tool == "unit_action" and args.get("action") == "delete":
            return "gate", "deleting a unit needs COMMAND approval."
        if not role_owned(entry["role"], owned_roles(key, members)):
            return "deny", f"unit {uid} belongs to {entry['role']}, not to you."
        if tool == "unit_action":
            base_role = entry["role"].split(":")[0]
            action = args.get("action")
            if action not in ROLE_UNIT_ACTIONS.get(base_role, set()):
                return "deny", f"action '{action}' is not allowed for a {base_role} unit."
        return "allow", ""
    if tool == "send_diplomatic_action":
        action = str(args.get("action", "")).upper()
        if action in WAR_ACTIONS:
            return ("allow", "") if "COMMAND" in members else (
                "gate", "war declarations and denouncements are COMMAND's decision.")
        if action in DIPLO_SAFE:
            return ("allow", "") if "DIPLO" in members else ("deny", f"{action} belongs to DIPLO.")
        return "deny", f"unknown diplomatic action {action}."
    if tool == "city_action":
        action = str(args.get("action", "")).lower()
        direct = set().union(*(CITY_DIRECT.get(m, set()) for m in members))
        if action in direct:
            return "allow", ""
        if action in CITY_GATED:
            return "gate", f"'{action}' is irreversible and needs COMMAND approval."
        return "deny", f"city action '{action}' is not yours."
    if tool == "propose_trade":
        if str(args.get("mode", "send")).lower() != "send" or "COMMAND" in members:
            return "allow", ""
        reasons = []
        if joint_war_target(args) > 0:
            reasons.append("a joint war is a war declaration")
        gold = state.get("treasury", {}).get("gold")
        cost = float(args.get("offer_gold") or 0) + 30 * float(args.get("offer_gold_per_turn") or 0)
        if cost > 0 and (gold is None or cost > 0.25 * gold):
            reasons.append("it gives away more than 25% of the treasury")
        offered = {r.strip().upper() for r in str(args.get("offer_resources") or "").split(",") if r.strip()}
        if offered & set(state.get("protected_resources", [])):
            reasons.append("it gives away a strategic resource SUPPLY needs")
        # civ6-mcp's propose_trade has no city argument today; this covers one being added to the fork.
        if any(v and re.match(r"offer_.*(city|cities)", k) for k, v in args.items()):
            reasons.append("it gives away a city")
        return ("gate", "; ".join(reasons)) if reasons else ("allow", "")
    if tool == "respond_to_trade" and is_true(args.get("accept")) and "COMMAND" not in members:
        reasons = [text for flag, text in (("cities_wanted_by", "gives away a city"),
                                           ("joint_wars_offered_by", "is a joint war"))
                   if deal_partner_in(flag, args, state)]
        if reasons:
            return "gate", (f"this deal {' and '.join(reasons)}. Do not accept it again; if COMMAND has not "
                            "approved it by the end of the turn, reject it.")
        return "allow", ""
    if tool == "change_government" and "COMMAND" not in members \
            and not state.get("turn_flags", {}).get("free_gov_swap"):
        return "gate", "changing government outside a free-swap turn needs COMMAND approval."
    if tool == "form_alliance" and "COMMAND" not in members:
        return "gate", "alliances need COMMAND approval."
    return "allow", ""

# --------------------------------------------------------------------------- state


def default_state() -> dict:
    return {
        "victory_condition": "domination", "turn": 0, "posture": "BUILD", "posture_since_turn": 0,
        "war_plan": {}, "standing_directives": {}, "unit_roster": {}, "unit_classes": {},
        "pending_roles": [], "dossiers": {}, "threat_board": [], "barbarians": [], "watchlist": [],
        "requests": [], "request_seq": 0, "decision_log": [], "lessons": [], "treasury": {},
        "protected_resources": [], "field_ready": {}, "last_reports": {}, "command_diary": {},
        "last_capture_turn": None, "turn_flags": {},
        "at_war": None, "war_alerts": [],  # player ids at war with us; civs that attacked since COMMAND last knew
    }


def merge_war_plan(old: dict, new: dict) -> dict:
    """Fold COMMAND's war plan into the current one, ignoring fields left blank.

    Small models copy the output template, so null, "", [], {}, a [0,0] tile and player 0 (us) all mean
    "no change". False is a real answer for a readiness-gate item. A new target drops the old one's details.
    """
    def blank(k: str, v: Any) -> bool:
        return v is None or v in ("", [], {}) or (k.endswith("_xy") and v == [0, 0]) \
            or (k == "target_player_id" and str(v) == "0")

    ours = ("declared_on_turn", "at_war_with")  # written by the orchestrator only
    new = {k: v for k, v in new.items() if k not in ours and not blank(k, v)}
    merged = dict(old)
    if new.get("target_civ") and old.get("target_civ") not in (None, "", new["target_civ"]):
        for k in ("target_player_id", "objective", "capital_xy", "staging_xy", "gate"):
            merged.pop(k, None)
    gate = new.pop("gate", None)
    merged.update(new)
    if isinstance(gate, dict):
        merged["gate"] = {**(merged.get("gate") or {}), **{k: v for k, v in gate.items() if v is not None and v != ""}}
    return merged


def load_state(path: str) -> dict:
    p = Path(path)
    state = default_state()
    if p.exists():
        state.update(json.loads(p.read_text()))
    return state


def save_state(path: str, state: dict) -> None:
    state["watchlist"] = state["watchlist"][-30:]
    state["decision_log"] = state["decision_log"][-50:]
    state["requests"] = [r for r in state["requests"] if r["status"] == "open"
                         or r.get("turn", 0) >= state["turn"] - 10]
    tmp = Path(path).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)

# --------------------------------------------------------------------------- backends


class Game(Protocol):
    tool_schemas: dict[str, dict]
    async def call(self, name: str, args: dict) -> str: ...


class LLM(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict] | None) -> dict: ...


def sdk_field(obj: Any, v2: str, v1: str) -> Any:
    """The mcp SDK renamed its fields from camelCase to snake_case in 2.x; read either."""
    return getattr(obj, v2) if hasattr(obj, v2) else getattr(obj, v1)


class CivMCP:
    """civ6-mcp over stdio (`uv run --directory <dir> civ-mcp`)."""

    def __init__(self, repo_dir: str):
        self.repo_dir = repo_dir
        self.tool_schemas: dict[str, dict] = {}

    async def __aenter__(self):
        from contextlib import AsyncExitStack
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        self._stack = AsyncExitStack()
        params = StdioServerParameters(command="uv", args=["run", "--directory", self.repo_dir, "civ-mcp"])
        read, write = await self._stack.enter_async_context(stdio_client(params))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()
        for t in (await self.session.list_tools()).tools:
            self.tool_schemas[t.name] = {"description": t.description or "", "parameters": sdk_field(t, "input_schema", "inputSchema")}
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()

    async def call(self, name: str, args: dict) -> str:
        result = await self.session.call_tool(name, arguments=args)
        text = "\n".join(getattr(c, "text", "") for c in result.content)
        return ("ERROR: " + text) if sdk_field(result, "is_error", "isError") else text


class OpenAICompatLLM:
    def __init__(self, cfg: Config):
        from openai import AsyncOpenAI
        self.client = AsyncOpenAI(base_url=cfg.base_url, api_key=cfg.api_key)
        self.cfg = cfg

    async def chat(self, messages: list[dict], tools: list[dict] | None) -> dict:
        kwargs: dict[str, Any] = {"model": self.cfg.model, "messages": messages,
                                  "temperature": self.cfg.temperature, "max_tokens": self.cfg.max_tokens}
        if tools:
            kwargs["tools"] = tools
        msg = (await self.client.chat.completions.create(**kwargs)).choices[0].message
        calls = []
        for i, tc in enumerate(msg.tool_calls or []):
            raw = tc.function.arguments
            try:
                args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
            except json.JSONDecodeError:
                args = {"__invalid_json__": raw}
            calls.append({"id": tc.id or f"call_{i}", "name": tc.function.name, "arguments": args})
        return {"content": msg.content, "tool_calls": calls}

# --------------------------------------------------------------------------- orchestrator


class Orchestrator:
    def __init__(self, cfg: Config, game: Game, llm: LLM, specs: dict[str, AgentSpec],
                 manual: dict[int, str], state: dict):
        self.cfg, self.game, self.llm = cfg, game, llm
        self.specs, self.manual, self.state = specs, manual, state
        self.lean = cfg.lean_mode
        self.log_path = Path(cfg.log_dir) / cfg.game_id if cfg.game_id else Path(cfg.log_dir)
        self.log_path.mkdir(parents=True, exist_ok=True)
        self._seq = 0
        self.halt = ""  # why the last turn stopped the run
        self._system_cache: dict[str, str] = {}

    # ---- logging -------------------------------------------------------------------
    def log(self, event: str, **data):
        self._seq += 1
        entry = {"t": round(time.time(), 1), "seq": self._seq, "turn": self.state["turn"], "event": event, **data}
        with open(self.log_path / f"turn_{self.state['turn']:04d}.jsonl", "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")

    def tooling(self, note: str):
        self.state["turn_flags"].setdefault("tooling", []).append(note)
        self.log("tooling", note=note)

    # ---- requests ------------------------------------------------------------------
    def add_request(self, frm: str, req: dict, proposed_call: dict | None = None) -> str:
        to = normalize_agent(req.get("to")) or "COMMAND"
        rtype = str(req.get("type", "INFO")).upper()
        self.state["request_seq"] += 1
        rid = f"r-{self.state['turn']:03d}-{self.state['request_seq'] % 1000:03d}"
        entry = {"id": rid, "from": frm, "to": to, "type": rtype,
                 "detail": str(req.get("detail") or req.get("reason") or req.get("item") or "")[:300],
                 "status": "open", "turn": self.state["turn"]}
        if proposed_call:
            entry["proposed_call"] = proposed_call
        self.state["requests"].append(entry)
        tf = self.state["turn_flags"]
        if rtype == "EMERGENCY":
            tf["emergency"] = True
        if to == "COMMAND" and rtype == "APPROVAL":
            tf["new_approval"] = True
        return rid

    def open_requests_for(self, members: list[str]) -> list[dict]:
        return [{k: r[k] for k in ("id", "from", "type", "detail")}
                for r in self.state["requests"] if r["status"] == "open" and r["to"] in members]

    def close_seen_requests(self, members: list[str]):
        for r in self.state["requests"]:
            if r["status"] == "open" and r["to"] in members and r["type"] != "APPROVAL":
                r["status"] = "seen"

    def expire_requests(self):
        for r in self.state["requests"]:
            if r["status"] == "open" and r["turn"] < self.state["turn"] - 5:
                r["status"] = "expired"

    # ---- roster --------------------------------------------------------------------
    async def load_unit_classes(self):
        try:
            out = await self.game.call("run_lua", {"code": UNIT_CLASS_LUA, "context": "gamecore"})
        except Exception as e:  # noqa: BLE001
            self.tooling(f"unit class query failed: {e}")
            return
        classes = {}
        for line in out.splitlines():
            parts = line.strip().split("|")
            if len(parts) == 4 and parts[0].startswith("UNIT_"):
                classes[parts[0]] = parts[1:]
        if len(classes) < 20:
            self.tooling("unit class query returned too few rows; using name heuristics")
        else:
            self.state["unit_classes"] = classes

    async def refresh_roster(self) -> list[dict]:
        text = await self.game.call("get_units", {})
        units = parse_units(text)
        if not units and self.state["unit_roster"]:
            # An error or unreadable reply looks like "no units"; syncing would erase COMMAND's assignments.
            self.tooling(f"get_units returned no units; roster kept as it was: {text[:200]}")
            return units
        if not self.state["unit_classes"]:
            await self.load_unit_classes()
        roster, seen = self.state["unit_roster"], set()
        for u in units:
            seen.add(u["id"])
            entry = roster.get(u["id"])
            if entry is None:
                role = self.pop_pending_role(u["type"]) or default_role(u["type"], self.state["unit_classes"])
                entry = roster[u["id"]] = {"role": role, "type": u["type"]}
                self.log("roster_add", unit=u["id"], type=u["type"], role=role)
            entry.update(xy=u["xy"], hp=u["hp"], needs_promotion=u["needs_promotion"])
        for uid in [k for k in roster if k not in seen]:
            self.log("roster_remove", unit=uid, **roster.pop(uid))
        return units

    def pop_pending_role(self, unit_type: str) -> str | None:
        for i, p in enumerate(self.state["pending_roles"]):
            if p["type"] == unit_type and self.state["turn"] - p["turn"] <= 15:
                return self.state["pending_roles"].pop(i)["role"]
        return None

    def roles_present(self, prefix: str) -> bool:
        return any(e["role"].startswith(prefix) for e in self.state["unit_roster"].values())

    def owner_key(self, role: str) -> str:
        """Agent key that commands units with this role."""
        base = role.split(":")[0]
        if base == "FIELD":
            return "MILITARY" if self.lean else role
        return group_of(base, self.lean)

    def field_armies(self) -> list[str]:
        armies = sorted({e["role"] for e in self.state["unit_roster"].values() if e["role"].startswith("FIELD:")})
        return armies

    # ---- scheduling ----------------------------------------------------------------
    def due(self, agent: str) -> bool:
        s, tf, turn = self.state, self.state["turn_flags"], self.state["turn"]
        posture = s["posture"]
        has_requests = bool(self.open_requests_for([agent]))
        if agent == "COMMAND":
            return turn % 5 == 0 or tf.get("first_run") or has_requests or tf.get("emergency") \
                or tf.get("capture") or tf.get("command_trigger")
        if agent == "DIPLO":
            return tf.get("diplo_pending") or turn % 10 == 0 or has_requests
        if agent == "INTEL":
            return posture in ("CAMPAIGN", "DEFEND") or turn % 3 == 0 or has_requests or tf.get("first_run")
        if agent == "FIELD":
            return posture in ("MOBILIZE", "CAMPAIGN") and self.roles_present("FIELD:")
        if agent == "NAVY":
            return self.roles_present("NAVY")
        if agent == "AIR":
            return self.roles_present("AIR")
        if agent == "OCCUPY":
            last = s.get("last_capture_turn")
            return tf.get("capture") or tf.get("capture_seen") or (last is not None and turn - last <= 10) or turn % 5 == 0 or has_requests
        if agent == "DOCTRINE":
            return turn % 10 == 0 or has_requests or tf.get("posture_changed") or tf.get("first_run")
        return True  # GUARD, SUPPLY, WORKS: every turn

    def pipeline(self) -> list[str]:
        if self.lean:
            return ["COMMAND", "NAVY", "AIR", "MILITARY", "OCCUPY", "COMMAND_LATE", "DOCTRINE", "ECONOMY"]
        return ["DIPLO_PENDING", "INTEL", "COMMAND", "DIPLO", "AIR", "NAVY", "FIELD", "GUARD",
                "OCCUPY", "COMMAND_LATE", "DOCTRINE", "SUPPLY", "WORKS"]

    def should_run(self, slot: str) -> list[str]:
        """Return the agent keys to run for a pipeline slot (possibly none)."""
        tf, ran = self.state["turn_flags"], self.state["turn_flags"].setdefault("ran", [])
        if slot == "COMMAND_LATE":
            late = tf.get("emergency") or tf.get("capture") or tf.get("new_approval")
            return ["COMMAND"] if late and tf.get("command_runs", 0) < 2 else []
        if slot == "DIPLO_PENDING":
            return ["DIPLO"] if tf.get("diplo_pending") else []
        if slot == "DIPLO" and "DIPLO" in ran:
            return []
        if slot == "FIELD":
            return self.field_armies() if self.due("FIELD") else []
        if self.lean and slot in LEAN_GROUPS:
            return [slot] if any(self.due(m) for m in LEAN_GROUPS[slot]) else []
        return [slot] if self.due(slot) else []

    # ---- agent execution -----------------------------------------------------------
    def briefing(self, key: str, members: list[str], blocker: str | None) -> str:
        s = self.state
        owned = owned_roles(key, members)
        brief: dict[str, Any] = {
            "turn": s["turn"], "posture": s["posture"], "war_plan": s["war_plan"],
            "directives": {m: s["standing_directives"].get(m, []) for m in members},
            "open_requests_to_you": self.open_requests_for(members),
            "your_units": [{"unit_id": uid, **{k: e.get(k) for k in ("role", "type", "xy", "hp", "needs_promotion")}}
                           for uid, e in s["unit_roster"].items() if role_owned(e["role"], owned)][:40],
        }
        if {"COMMAND", "INTEL", "FIELD", "NAVY", "DIPLO"} & set(members):
            brief["dossiers"] = s["dossiers"]
        if {"COMMAND", "GUARD", "INTEL", "WORKS"} & set(members):
            brief["threat_board"] = s["threat_board"]
        if "COMMAND" in members:
            brief["watchlist"] = s["watchlist"][-10:]
            brief["field_ready"] = s["field_ready"]
            brief["unit_roles"] = dict(list({uid: e["role"] for uid, e in s["unit_roster"].items()
                                             if e["role"] not in ("WORKS", "INTEL")}.items())[:60])
            brief["last_reports"] = {k: v for k, v in s["last_reports"].items() if k != "COMMAND"}
        if "FIELD" in members:
            brief["war_declared_this_turn"] = s["war_plan"].get("declared_on_turn") == s["turn"]
        if "SUPPLY" in members:
            brief["treasury"] = s["treasury"]
        if "OCCUPY" in members:
            brief["last_capture_turn"] = s.get("last_capture_turn")
        text = "BRIEFING\n" + json.dumps(brief, separators=(",", ":"), default=str)
        if blocker:
            text += (f"\n\nEND-TURN BLOCKER: {blocker}\nResolve only this blocker, "
                     "then reply with your JSON report.")
        return text

    def tool_defs(self, members: list[str]) -> list[dict]:
        defs = []
        for name in tools_for(members, self.specs):
            schema = self.game.tool_schemas.get(name)
            if schema is None:
                continue
            defs.append({"type": "function", "function": {
                "name": name, "description": schema["description"][: self.cfg.tool_description_chars],
                "parameters": schema["parameters"]}})
        return defs

    async def execute(self, key: str, members: list[str], tool: str, args: dict) -> str:
        if "__invalid_json__" in args:
            return "DENIED: your tool arguments were not valid JSON."
        allowed = set(tools_for(members, self.specs))
        if tool == "respond_to_trade" and is_true(args.get("accept")):
            # Read the deal now: one can arrive in the middle of a turn.
            try:
                pending = await self.game.call("get_pending_trades", {})
            except Exception as e:  # noqa: BLE001
                pending = f"ERROR: {e}"
            if "pending trade deal" not in pending:  # in both "No pending trade deals." and "2 pending trade deal(s):"
                self.tooling(f"{key} respond_to_trade: could not read the deal: {pending[:200]}")
                return "DENIED: the pending deal could not be read, so it was not accepted."
            self.state["turn_flags"]["cities_wanted_by"] = cities_wanted_by(pending)
            self.state["turn_flags"]["joint_wars_offered_by"] = joint_wars_offered_by(pending)
        verdict, reason = check_call(key, members, allowed, tool, args, self.state)
        if verdict == "deny":
            self.log("denied", agent=key, tool=tool, args=args, reason=reason)
            return f"DENIED: {reason}"
        if verdict == "gate":
            rid = self.add_request(key, {"to": "COMMAND", "type": "APPROVAL",
                                         "detail": f"{tool} {json.dumps(args)} — {reason}"},
                                   proposed_call={"tool": tool, "args": args})
            self.log("gated", agent=key, tool=tool, args=args, request=rid)
            return f"BLOCKED: {reason} Approval request {rid} filed to COMMAND."
        try:
            result = await self.game.call(tool, args)
        except Exception as e:  # noqa: BLE001
            self.tooling(f"{key} {tool} raised {e}")
            return f"ERROR: {e}"
        self.after_call(key, tool, args, result)
        return result

    def after_call(self, key: str, tool: str, args: dict, result: str):
        self.log("call", agent=key, tool=tool, args=args, result=result)
        ok = not result.startswith(("ERROR", "Error", "ERR"))
        if tool == "send_diplomatic_action" and ok and str(args.get("action", "")).upper() in WAR_ACTIONS - {"DENOUNCE"}:
            self.state["war_plan"]["declared_on_turn"] = self.state["turn"]
            self.state["war_plan"]["at_war_with"] = args.get("other_player_id")
            if str(args.get("other_player_id")).isdigit() and self.state["at_war"] is not None:
                self.state["at_war"].append(int(args["other_player_id"]))
            self.state["decision_log"].append({"turn": self.state["turn"], "agent": key,
                                               "action": f"declared {args.get('action')} on player {args.get('other_player_id')}"})
        if tool == "change_government" and ok:
            self.state["turn_flags"]["free_gov_swap"] = False

    def fit(self, key: str, messages: list[dict], tools: list[dict] | None):
        """Keep the conversation inside the window: a local server cuts the overflow from the start, silently."""
        budget = self.cfg.context_tokens - self.cfg.max_tokens
        before = estimate_tokens(messages, tools)
        if before <= budget:
            return
        fitted = fit_context(messages, tools, budget)
        after = estimate_tokens(messages, tools)
        self.log("context_trim", agent=key, before=before, after=after, budget=budget)
        if not fitted:
            self.tooling(f"{key} needs about {after} tokens but only {budget} fit in context_tokens")

    async def run_agent(self, key: str, blocker: str | None = None) -> dict:
        members = members_of(key, self.lean)
        if key not in self._system_cache:
            self._system_cache[key] = build_system_prompt(key, members, self.specs, self.manual)
        messages = [{"role": "system", "content": self._system_cache[key]},
                    {"role": "user", "content": self.briefing(key, members, blocker)}]
        tools = self.tool_defs(members)
        max_steps = self.cfg.max_steps_blocker if blocker else self.cfg.max_steps_per_agent
        self.log("agent_start", agent=key, members=members, blocker=blocker,
                 **({"briefing": messages[1]["content"]} if self.cfg.log_briefings else {}))
        report, retried = None, False
        for step in range(max_steps):
            self.fit(key, messages, tools)
            out = await self.llm.chat(messages, tools)
            self.log("llm_step", agent=key, step=step, content=out.get("content"),
                     tool_calls=[{"name": tc["name"], "arguments": tc["arguments"]} for tc in out["tool_calls"]])
            if out["tool_calls"]:
                messages.append({"role": "assistant", "content": out.get("content") or "", "tool_calls": [
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": json.dumps(tc["arguments"])}}
                    for tc in out["tool_calls"]]})
                for tc in out["tool_calls"]:
                    result = await self.execute(key, members, tc["name"], tc["arguments"])
                    messages.append({"role": "tool", "tool_call_id": tc["id"],
                                     "content": result[: self.cfg.tool_result_chars]})
                continue
            report = extract_json(out.get("content"))
            if report is not None or retried:
                break
            retried = True
            messages += [{"role": "assistant", "content": out.get("content") or ""},
                         {"role": "user", "content": "That was not valid JSON. Reply with ONLY the JSON report object."}]
        if report is None:
            messages.append({"role": "user", "content": "Step limit reached. Reply now with ONLY your JSON report."})
            self.fit(key, messages, None)
            out = await self.llm.chat(messages, None)
            report = extract_json(out.get("content"))
        if report is None:
            self.tooling(f"{key} produced no valid JSON report")
            report = {"agent": key, "error": "no_valid_report"}
        self.state["turn_flags"].setdefault("ran", []).extend(members)
        if "COMMAND" in members:
            tf = self.state["turn_flags"]
            tf["command_runs"] = tf.get("command_runs", 0) + 1
            for flag in ("emergency", "new_approval", "command_trigger"):
                tf.pop(flag, None)
            if tf.pop("capture", None):
                tf["capture_seen"] = True
        self.close_seen_requests(members)
        await self.process_report(key, members, report)
        self.log("report", agent=key, report=report)
        return report

    # ---- report processing ---------------------------------------------------------
    async def process_report(self, key: str, members: list[str], report: dict):
        subs = report.get("reports") if isinstance(report.get("reports"), dict) else None
        pairs = [(normalize_agent(k) or k, v) for k, v in subs.items()] if subs else [(members[0], report)]
        for agent, r in pairs:
            if isinstance(r, dict):
                await self.process_one(agent, key, r)

    async def process_one(self, agent: str, key: str, r: dict):
        s, tf = self.state, self.state["turn_flags"]
        for req in r.get("requests") or []:
            if isinstance(req, dict):
                self.add_request(agent, req)
        label = agent
        if agent == "FIELD":
            label = key if key.startswith("FIELD:") else f"FIELD:{r.get('army') or 'army_1'}"
        diary = r.get("diary") or {}
        if isinstance(diary, dict):
            tf.setdefault("diary", {}).setdefault(label, diary)
        s["last_reports"][label] = json.dumps(r, default=str)[:500]
        if agent == "COMMAND":
            await self.handle_command(r)
        elif agent == "INTEL":
            if isinstance(r.get("threat_board"), list):
                s["threat_board"] = r["threat_board"]
            for d in r.get("dossier_updates") or []:
                if isinstance(d, dict) and d.get("civ"):
                    s["dossiers"].setdefault(d["civ"], {}).update(d, last_seen_turn=s["turn"])
            if isinstance(r.get("barbarians"), list):
                s["barbarians"] = r["barbarians"]
            for a in r.get("victory_alerts") or []:
                if isinstance(a, dict) and float(a.get("pct") or 0) >= 60:
                    tf["command_trigger"] = True
                    s["watchlist"].append({"type": "victory", "note": f"{a.get('civ')} {a.get('type')} {a.get('pct')}%", "since": s["turn"]})
        elif agent == "GUARD":
            for c in r.get("cities") or []:
                if isinstance(c, dict) and str(c.get("level")).upper() == "RED":
                    tf["emergency"] = True
                    s["watchlist"].append({"type": "threat", "note": f"RED at {c.get('city')}", "since": s["turn"]})
        elif agent == "FIELD":
            army = label.split(":", 1)[1]
            s["field_ready"][army] = bool(r.get("ready"))
            if r.get("captured"):
                tf["capture"] = True
                s["last_capture_turn"] = s["turn"]
        elif agent == "SUPPLY":
            for k in ("gold", "gold_per_turn", "reserve"):
                if isinstance(r.get(k), (int, float)):
                    s["treasury"][k] = r[k]
            for item in (r.get("production_set") or []) + (r.get("purchases") or []):
                if isinstance(item, dict) and str(item.get("item", "")).startswith("UNIT_") and item.get("role"):
                    if not valid_role(item["role"]):
                        self.tooling(f"SUPPLY tagged {item['item']} with unknown role {str(item['role'])[:40]!r}; "
                                     "it will get the default role")
                        continue
                    s["pending_roles"].append({"type": item["item"], "role": item["role"], "turn": s["turn"]})
            gaps = [g.get("resource") for g in r.get("resource_gaps") or [] if isinstance(g, dict)]
            s["protected_resources"] = [g.upper() if g.upper().startswith("RESOURCE_") else "RESOURCE_" + g.upper()
                                        for g in gaps if g]
        elif agent == "DIPLO":
            if isinstance(r.get("readiness"), dict):
                s["diplo_readiness"] = r["readiness"]
        elif agent == "OCCUPY":
            for c in r.get("loyalty") or []:
                if isinstance(c, dict) and c.get("risk") == "high":
                    s["watchlist"].append({"type": "loyalty", "note": f"{c.get('city')} loyalty {c.get('loyalty')} ({c.get('per_turn')}/t)", "since": s["turn"]})
        elif agent == "WORKS":
            for inc in r.get("incidents") or []:
                s["watchlist"].append({"type": "incident", "note": str(inc)[:200], "since": s["turn"]})

    async def handle_command(self, r: dict):
        s, tf = self.state, self.state["turn_flags"]
        # The plan first: a posture change is judged against the target named in the same report.
        if isinstance(r.get("war_plan"), dict):
            s["war_plan"] = merge_war_plan(s["war_plan"], r["war_plan"])
        posture = str(r.get("posture", "")).upper()
        if posture in WAR_POSTURES and posture != s["posture"] and not s["war_plan"].get("target_civ"):
            self.tooling(f"COMMAND asked for {posture} without a target; posture stays {s['posture']}")
        elif posture in POSTURES and posture != s["posture"]:
            s["decision_log"].append({"turn": s["turn"], "agent": "COMMAND", "action": f"posture {s['posture']} -> {posture}"})
            s["posture"], s["posture_since_turn"], tf["posture_changed"] = posture, s["turn"], True
        for d in r.get("decisions") or []:
            if isinstance(d, dict):
                await self.apply_decision(d)
        if isinstance(r.get("directives"), dict):
            for agent, lines in r["directives"].items():
                a = normalize_agent(agent)
                if not a or not isinstance(lines, list):
                    continue
                lines = [str(x)[:200] for x in lines if x and str(x).strip()][:3]
                if [x.strip().upper() for x in lines] == ["NONE"]:
                    s["standing_directives"][a] = []
                elif lines:  # an empty list means "no change"
                    s["standing_directives"][a] = lines
        for c in r.get("roster_changes") or []:
            uid = str(c.get("unit_id")) if isinstance(c, dict) else None
            role = str(c.get("to", "")) if isinstance(c, dict) else ""
            if uid in s["unit_roster"] and valid_role(role):
                s["unit_roster"][uid]["role"] = role
        diary = r.get("diary") or {}
        if isinstance(diary, dict) and (diary.get("strategic") or diary.get("hypothesis")):
            s["command_diary"] = {"turn": s["turn"], "strategic": diary.get("strategic", ""),
                                  "hypothesis": diary.get("hypothesis", "")}

    async def execute_approved(self, call: dict) -> tuple[str, str]:
        """Send a call COMMAND approved. Never retried: after an error the game may still have acted on it."""
        tool, args = call["tool"], call["args"]
        if breaks_war_switch(tool, args, self.state):
            self.log("denied", agent="COMMAND(approved)", tool=tool, args=args, reason=WAR_SWITCHED_OFF)
            return "denied", WAR_SWITCHED_OFF
        try:
            result = await self.game.call(tool, args)
        except Exception as e:  # noqa: BLE001
            self.tooling(f"approved {tool} raised {e}; it may or may not have happened")
            return "failed", f"ERROR: {e}"[:200]
        self.after_call("COMMAND(approved)", tool, args, result)
        if result.startswith(("ERROR", "Error", "ERR")):
            self.tooling(f"approved {tool} failed: {result[:200]}")
            return "failed", result[:200]
        return "executed", result[:200]

    async def apply_decision(self, d: dict):
        req = next((q for q in self.state["requests"] if q["id"] == d.get("request_id")), None)
        if req is None or req["status"] != "open":
            return
        verdict = str(d.get("verdict", "")).upper()
        req["verdict_reason"] = str(d.get("reason", ""))[:200]
        if verdict == "APPROVE" and req.get("proposed_call"):
            req["status"], req["result"] = await self.execute_approved(req["proposed_call"])
        elif verdict == "APPROVE":
            req["status"] = "approved"
        else:
            req["status"] = "denied" if verdict == "DENY" else "modified"
        self.state["decision_log"].append({"turn": self.state["turn"], "agent": "COMMAND",
                                           "action": f"{verdict} {req['id']}", "reason": req["verdict_reason"]})

    # ---- end of turn ---------------------------------------------------------------
    def assemble_diary(self) -> dict:
        s, tf = self.state, self.state["turn_flags"]
        d = tf.get("diary", {})
        tactical = " ".join(f"{k}: {v.get('tactical')}" for k, v in d.items() if v.get("tactical"))
        strategic = [s["command_diary"].get("strategic", "")] + [
            d[a].get("strategic", "") for a in ("DIPLO", "DOCTRINE") if a in d]
        cd = s["command_diary"]
        hypothesis = cd.get("hypothesis", "")
        if hypothesis and cd.get("turn") != s["turn"]:
            hypothesis += f" (carried from turn {cd.get('turn')})"
        planning = " | ".join(f"{a}: {'; '.join(v)}" for a, v in s["standing_directives"].items() if v)
        cut = lambda x: x[:1200]  # noqa: E731
        return {
            "tactical": cut(tactical or "Routine turn; no combat."),
            "strategic": cut(" ".join(x for x in strategic if x) or
                             f"Posture {s['posture']}; target {s['war_plan'].get('target_civ') or 'none'}."),
            "tooling": cut("; ".join(tf.get("tooling", [])) or "No issues"),
            "planning": cut(planning or "Continue current posture."),
            "hypothesis": cut(hypothesis or "No new hypothesis."),
        }

    async def end_turn(self) -> bool:
        diary = self.assemble_diary()
        self.log("diary", diary=diary)
        blocked = 0
        for _ in range(12):  # 5 blocked results at most; the rest is room for war declarations
            try:
                result = await self.game.call("end_turn", diary)
            except Exception as e:  # noqa: BLE001
                result = f"ERROR: {e}"
            kind = classify_end_turn(result, self.state["turn"])
            self.log("end_turn", result=result[:1500], outcome=kind)
            self.state["war_alerts"] += war_declarers(result)
            if kind in ("game_over", "run_aborted", "turn_regressed"):
                return self.stop(kind, result)
            if kind == "advanced" or await self.turn_passed():
                return True
            if kind == "war":
                continue  # the server closed the declaration and asks for end_turn again
            routes = parse_blockers(result)
            if all(h == "UNKNOWN" for h, _ in routes):
                return self.stop("turn_did_not_advance", result)
            blocked += 1
            if blocked == 5:
                break
            for handler, line in routes:
                await self.handle_blocker(handler, line)
            if await self.turn_passed():  # answering a proposal can let the turn finish by itself
                return True
        return self.stop("turn_did_not_advance", "still blocked after repeated end_turn calls")

    def stop(self, reason: str, detail: str) -> bool:
        self.halt = reason
        self.tooling(f"{reason}: {detail[:300]}")
        return False

    async def turn_passed(self) -> bool:
        """Ask the game for the turn number. Calling end_turn when it has moved on would skip a turn."""
        try:
            now = parse_turn(await self.game.call("get_game_overview", {}))
        except Exception:  # noqa: BLE001
            return False
        return now is not None and now > self.state["turn"]

    async def observe_wars(self):
        """Tell COMMAND about civs that declared war on us since last turn."""
        s = self.state
        try:
            wars = parse_wars(await self.game.call("get_diplomacy", {}))
        except Exception as e:  # noqa: BLE001
            self.tooling(f"could not check for wars: {e}")
            wars = None
        if wars is not None:
            if s["at_war"] is not None:  # the first look is the baseline
                s["war_alerts"] += [civ for pid, civ in wars.items() if pid not in s["at_war"]]
            s["at_war"] = list(wars)
        for civ in dict.fromkeys(s["war_alerts"]):
            s["watchlist"].append({"type": "war", "note": f"{civ} declared war on us", "since": s["turn"]})
            s["turn_flags"]["command_trigger"] = True
            self.log("war_declared_on_us", civ=civ)
        s["war_alerts"] = []

    async def handle_blocker(self, handler: str, line: str):
        tf = self.state["turn_flags"]
        if handler == "AUTO":
            return
        if handler == "UNKNOWN":
            self.tooling(f"unknown blocker: {line}")
            return
        if handler == "SKIP_UNITS":
            await self.game.call("skip_remaining_units", {})
            self.tooling("skipped units no agent moved")
            return
        if handler == "PROMOTION":
            units = await self.refresh_roster()
            owners = {self.state["unit_roster"][u["id"]]["role"] for u in units if u["needs_promotion"]}
            keys = {self.owner_key(r) for r in owners} or {self.owner_key("GUARD")}
            for k in sorted(keys):
                await self.run_agent(k, blocker=line)
            return
        if "government" in line.lower():
            tf["free_gov_swap"] = True
        await self.run_agent(group_of(handler, self.lean), blocker=line)

    # ---- history -------------------------------------------------------------------
    async def snapshot(self):
        """Read-only picture of the world at the start of the turn. No model involved."""
        every = self.cfg.snapshot_every
        if not every or (self.state["turn"] % every and not self.state["turn_flags"].get("first_run")):
            return
        data = {}
        for tool in self.cfg.snapshot_tools:
            try:
                data[tool] = await self.game.call(tool, {})
            except Exception as e:  # noqa: BLE001
                data[tool] = f"ERROR: {e}"
        self.log("snapshot", **data)

    def units_by_role(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for e in self.state["unit_roster"].values():
            counts[e["role"]] = counts.get(e["role"], 0) + 1
        return dict(sorted(counts.items()))

    async def close_run(self, reason: str):
        """End-of-run record: final snapshot plus civ6-mcp's own diary, if the server offers it."""
        self.log("run_end", reason=reason)
        await self.snapshot()
        if "get_diary" in getattr(self.game, "tool_schemas", {}):
            try:
                self.log("mcp_diary", text=await self.game.call("get_diary", {}))
            except Exception as e:  # noqa: BLE001
                self.log("mcp_diary", error=str(e))

    # ---- turn ----------------------------------------------------------------------
    async def play_turn(self) -> bool:
        s = self.state
        self.halt = ""
        overview = await self.game.call("get_game_overview", {})
        turn = parse_turn(overview)
        if turn is None:
            raise RuntimeError(f"could not read turn from overview: {overview[:200]}")
        if s["turn"] and turn < s["turn"]:
            raise RuntimeError(f"turn went backwards ({s['turn']} -> {turn}); a wrong save may be loaded")
        first = s["turn"] == 0
        s["turn"], s["turn_flags"] = turn, {"first_run": first, "allow_war": self.cfg.allow_war}
        gold, gpt = parse_gold(overview)
        if gold is not None:
            s["treasury"].update(gold=gold, gold_per_turn=gpt)
        self.log("turn_start", overview=overview, posture=s["posture"])
        await self.snapshot()
        self.expire_requests()
        await self.observe_wars()
        await self.refresh_roster()
        pend = (await self.game.call("get_pending_diplomacy", {})) + (await self.game.call("get_pending_trades", {}))
        s["turn_flags"]["diplo_pending"] = "No pending diplomacy" not in pend or "No pending trade" not in pend
        for slot in self.pipeline():
            for key in self.should_run(slot):
                await self.run_agent(key)
        ok = await self.end_turn()
        self.log("turn_end", advanced=ok, posture=s["posture"], war_plan=s["war_plan"], treasury=s["treasury"],
                 units_by_role=self.units_by_role(), agents_ran=s["turn_flags"].get("ran", []),
                 decisions=[d for d in s["decision_log"] if d.get("turn") == s["turn"]])
        s["turn_flags"].pop("diary", None)
        save_state(self.cfg.state_path, s)
        return ok

# --------------------------------------------------------------------------- CLI


def dry_run(cfg: Config):
    specs, manual = load_cadre(cfg.cadre_dir)
    missing = [a for a in AGENTS if a not in specs]
    print(f"Loaded {len(specs)} agents, {len(manual)} manual sections. Missing agents: {missing or 'none'}")
    for mode, lean in (("FULL", False), ("LEAN", True)):
        keys = [k for k in (LEAN_GROUPS if lean else AGENTS)]
        print(f"\n{mode} MODE")
        print(f"{'agent':<10} {'tools':>5} {'prompt≈':>8} {'+schemas≈':>10}  unknown tools")
        for key in keys:
            members = members_of(key, lean)
            prompt = build_system_prompt(key, members, specs, manual)
            tools = tools_for(members, specs)
            unknown = [t for t in tools if t not in KNOWN_TOOLS]
            est = len(prompt) // 4
            print(f"{key:<10} {len(tools):>5} {est:>8} {est + 250 * len(tools):>10}  {unknown or ''}")
    print("\nTokens ≈ chars/4. '+schemas' assumes ~250 tokens per tool schema; the briefing and "
          "tool results come on top.")


async def main_async(cfg: Config, turns: int):
    specs, manual = load_cadre(cfg.cadre_dir)
    state = load_state(cfg.state_path)
    async with CivMCP(cfg.civ6_mcp_dir) as game:
        missing = [t for a in specs.values() for t in a.tools if t not in game.tool_schemas]
        if missing:
            print(f"warning: server lacks tools named in prompts: {sorted(set(missing))}", file=sys.stderr)
        if cfg.lean_mode and cfg.allow_war:
            print("warning: lean mode lets COMMAND+DIPLO declare war, raze and trade with no second check; "
                  "set allow_war = false or use --full (see README)", file=sys.stderr)
        orch = Orchestrator(cfg, game, OpenAICompatLLM(cfg), specs, manual, state)
        try:
            for _ in range(turns):
                if not await orch.play_turn():
                    print(f"Stopping for a human: {orch.halt}. See logs.", file=sys.stderr)
                    await orch.close_run(orch.halt)
                    return 0 if orch.halt == "game_over" else 1
                print(f"turn {state['turn']} done — posture {state['posture']}")
        except Exception as e:
            orch.log("run_end", reason="exception", error=repr(e))
            raise
        await orch.close_run("turns_complete")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="cadre.toml")
    ap.add_argument("--turns", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--full", action="store_true", help="run all eleven agents (disable lean mode)")
    args = ap.parse_args()
    cfg = Config.load(args.config)
    if args.full:
        cfg.lean_mode = False
    if args.dry_run:
        dry_run(cfg)
        return 0
    if not cfg.model or not cfg.civ6_mcp_dir:
        sys.exit("Set [llm].model and [game].civ6_mcp_dir in the config.")
    return asyncio.run(main_async(cfg, args.turns or cfg.turns_to_play))


if __name__ == "__main__":
    sys.exit(main())
