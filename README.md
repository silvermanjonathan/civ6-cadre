# Civ VI Domination Cadre — Agent Instructions

A team of eleven agents that plays Civilization VI (Gathering Storm) through **civ6-mcp** with one goal: a **Domination victory**. Every rival's original capital must be ours, and our own must never fall.

**Sources.** The rules come from the Civ VI manual in this project (page numbers cited as "p.X"). Tool names and behavior come from the civ6-mcp server code and its `AGENTS.md`. The hard rules in Field Manual §9 come from the repo's devlogs of earlier agent games, including two failed Macedon domination attempts. The manual covers the base game, so Gathering Storm rules it doesn't cover are tagged **[GS]**, and anything uncertain is tagged **[verify]**.

## Files

| File | What it is |
|---|---|
| `field_manual.md` | Shared rules of war. Each agent loads only the sections its prompt lists. |
| `agents/01–11_*.md` | One system prompt per agent. |
| `war_state.example.json` | The shared state the orchestrator keeps between turns. It extends the state object from the earlier design chat (victory commitment, standing directives, decision log, watchlist). |
| `orchestrator.py` | The turn loop in plain Python. Runs the agents, enforces the rules below in code, ends the turn. |
| `chronicle.py` | Turns the journal in `logs/` into a readable game history and a CSV of per-turn numbers. |
| `test_orchestrator.py` | 39 offline tests with a fake game and a scripted model. |
| `cadre.example.toml`, `requirements.txt` | Config template and the two dependencies (`mcp`, `openai`). |

## Quick start

1. `pip install -r requirements.txt` (Python 3.12+, same as civ6-mcp).
2. Copy `cadre.example.toml` to `cadre.toml`. Set `civ6_mcp_dir` and `model`.
3. `python orchestrator.py --config cadre.toml --dry-run`: checks every prompt parses and prints each agent's context budget. No game or model needed.
4. `python -m pytest -q`: the offline tests.
5. With Civ VI running and the tuner on: `python orchestrator.py --config cadre.toml --turns 1`. Read `logs/turn_NNNN.jsonl`, then go up from there.

**Raise your model server's context window to at least 16k tokens.** Local servers often default to a small window and silently cut off the start of the system prompt, which is where each agent's role lives. In Ollama that's the context-length setting (environment variable or `num_ctx` in a Modelfile; check your version's docs). Set `context_tokens` in `cadre.toml` to the same number: the orchestrator shortens older tool results so that each conversation stays inside it, and never cuts the role or the briefing.

## The cadre

| # | Agent | Job | Runs |
|---|---|---|---|
| 01 | **COMMAND** | Victory plan, target choice, war and peace, approvals, unit roster | Every 5 turns + triggers |
| 02 | **INTEL** | Rival dossiers, threat board, recon, spies, victory-race watch | Every turn at war; every 3 turns otherwise |
| 03 | **FIELD** (one per army) | Staging and siege tactics; takes the objective city | Every turn in MOBILIZE and CAMPAIGN |
| 04 | **GUARD** | City defense, garrisons, barbarians, protecting the original capital | Every turn |
| 05 | **NAVY** | Coastal defense, coastal sieges, amphibious escort | Every turn once we have warships |
| 06 | **AIR** | Air superiority, bombers, balloons; WMDs only on order | Every turn after Flight |
| 07 | **SUPPLY** | Production, treasury, strategic resources, upgrades, force templates | Every turn (cheap when idle) |
| 08 | **WORKS** | Settlers, builders, traders, military engineers; moves and activates non-military Great People | Every turn |
| 09 | **DOCTRINE** | Research, civics, government, policies, Great People recruitment, religion | On blockers + every 10 turns |
| 10 | **DIPLO** | Isolates the target, trades, city-states, World Congress | On pending diplomacy + every 10 turns |
| 11 | **OCCUPY** | Captured cities, governors, loyalty, amenities | On capture; every turn for 10 turns after; every 5 turns |

**Postures** (Field Manual §10) are the switch every agent keys off: BUILD → MOBILIZE → CAMPAIGN → CONSOLIDATE → (next target), with DEFEND able to interrupt any of them. COMMAND sets the posture.

## Orchestrator (`orchestrator.py`)

The loop is deterministic Python, not an agent. It does the routing, keeps `war_state.json`, and calls agents in a fixed order. Small local models do much better filling one narrow role at a time than coordinating each other.

**Each turn:**
1. `get_game_overview` (turn and gold), `get_units` (refresh the roster), `get_pending_diplomacy`, `get_pending_trades`. If the turn went backwards (a wrong save was loaded), stop for a human.
2. **DIPLO** first if anything diplomatic is pending, since it blocks the turn.
3. **INTEL** on its schedule.
4. **COMMAND** if it's due, it has open requests, or a trigger fired.
5. **DIPLO** again if it's due and hasn't run (after COMMAND, so it can act on fresh directives).
6. **Strike order:** AIR → NAVY → FIELD (each army) → GUARD. Enemies don't move during our turn, so the order only matters for shared targets: city HP should drop before FIELD's capture check.
7. **OCCUPY** if a capture happened or it's due.
8. **COMMAND again (late)** if something arose after its first run: a RED city, a capture, or an approval request filed this turn. At most two COMMAND runs per turn.
9. **DOCTRINE** if due; its blockers are handled at end of turn.
10. **SUPPLY**, then **WORKS**.
11. `end_turn` with the assembled diary. If it returns a blocker, route it (table below) and call again, up to 5 times. If a blocker can't be routed, stop and leave it for a human. The turn counts as finished only when the game's turn number goes up. If a rival declares war while the turn is ending, call `end_turn` again and run COMMAND first next turn. Stop the run on game over.
12. Save `war_state.json` (atomic write). Requests expire after 5 turns.

**Unit roles on first sight.** The orchestrator classifies unit types once per game with a single fixed, read-only `run_lua` query in the `gamecore` context (unit domain and class from the rules database), falling back to name matching if that fails. This is the only Lua it runs, and agents can't call `run_lua` at all. Units SUPPLY built with a role tag get that role when they appear.

**Blocker routing** (civ6-mcp blocker names):

| Blocker | Agent |
|---|---|
| Units without orders | agents had their chance; `skip_remaining_units` and log it to `tooling` |
| Production | SUPPLY |
| Research, civic, policy slot, dedication, pantheon, government change (also unlocks a free swap) | DOCTRINE |
| Promotion | owners of the units flagged NEEDS PROMOTION |
| Stacked units | GUARD |
| Governor appointment or idle governor | OCCUPY |
| Envoys, World Congress session, pending diplomacy or trade | DIPLO |
| City capture or disloyal city | nobody: the server keeps the city by itself. To raze or free one, OCCUPY must file it and COMMAND approve it before `end_turn` |
| World Congress results, spy escape | automatic (no agent) |

**Diary for `end_turn`** (all five fields required):
- `tactical` = join the `diary.tactical` lines from FIELD, GUARD, NAVY, AIR, WORKS, INTEL, OCCUPY and SUPPLY (trim each to one sentence).
- `strategic` = COMMAND's latest `diary.strategic`, plus DIPLO and DOCTRINE lines if they ran.
- `tooling` = the orchestrator's own error log for this turn, or "No issues".
- `planning` = COMMAND's current directives, flattened.
- `hypothesis` = COMMAND's latest `diary.hypothesis`. If COMMAND didn't run this turn, reuse it and add "(carried from turn N)".

## Unit ownership

- Every unit has exactly one owner in `war_state.unit_roster`. **An agent only acts on its own units.** This is what keeps two agents from moving the same unit.
- Default roles for new or unknown units: recon → INTEL, civilians → WORKS, naval → NAVY, air → AIR, land military → GUARD. Only COMMAND moves a unit into a FIELD army.
- SUPPLY tags each unit it produces or buys with the role from the request or template.

## Requests and approvals

Agents coordinate through `requests` in `war_state`. Each has an id (`r-<turn>-<nnn>`), `from`, `to`, `type`, `detail` and `status`. A request is shown to its recipient in the briefing, then marked `seen`; APPROVAL requests stay open until COMMAND rules on them.

**Gated calls become requests automatically.** When an agent attempts a call that needs approval, the orchestrator doesn't send it. It stores the exact call in an APPROVAL request and tells the agent `BLOCKED`. When COMMAND answers `APPROVE`, the orchestrator executes the stored call itself. No agent ever has to repeat it. Accepting an incoming deal that takes one of our cities is gated the same way.

| Type | Routed to | Handling |
|---|---|---|
| APPROVAL | COMMAND | COMMAND runs this turn if the request is time-critical; otherwise at its next run |
| EMERGENCY | COMMAND and SUPPLY | Triggers COMMAND this turn. SUPPLY buys a defender (pre-approved) |
| PRODUCTION / PURCHASE | SUPPLY | Next SUPPLY run |
| ESCORT / HOLD | GUARD or FIELD | Next run of that agent |
| GOVERNOR | OCCUPY | Next OCCUPY run |
| REINFORCE / SUPPORT | COMMAND | Reassignment decision |

## Tool allocation and risk

The 76 civ6-mcp tools sorted by owner and risk. **Gated** means COMMAND must approve the call first. `check_call()` in the orchestrator enforces every row of this table, plus unit ownership and which unit actions each role may use.

| Owner | Read (safe) | Write (routine) | Gated / irreversible |
|---|---|---|---|
| **Orchestrator** | `get_game_overview`, `get_notifications`, `get_pending_diplomacy`, `get_pending_trades`, `get_diary`, `list_saves` | `end_turn`, `dismiss_popup`, `skip_remaining_units` | `load_save`, `load_game_save`, `load_save_from_menu`, `restart_and_load`, `kill_game`, `launch_game` (human or recovery only) |
| **COMMAND** | `get_victory_progress`, `get_diplomacy`, `get_pathing_estimate` | — | `send_diplomatic_action` (DENOUNCE, DECLARE_*), `propose_peace`, `form_alliance`, `city_action` (raze, liberate) |
| **INTEL** | `get_units`, `get_map_area`, `get_strategic_map`, `get_spies`, `get_religion_spread` | `unit_action` (recon), `spy_action` | — |
| **FIELD / NAVY / AIR** | `get_units`, `get_map_area`, `get_unit_promotions` | `unit_action` (own units), `promote_unit` | `unit_action` delete |
| **GUARD** | `get_cities` | `unit_action` (own units), `city_action` attack, `promote_unit` | — |
| **SUPPLY** | `get_city_production`, `get_empire_resources`, `get_district_advisor`, `get_purchasable_tiles`, `get_wonder_advisor` | `set_city_production`, `purchase_item`, `upgrade_unit`, `purchase_tile`, `set_city_focus` | — |
| **WORKS** | `get_builder_tasks`, `get_settle_advisor`, `get_global_settle_advisor`, `get_trade_routes`, `get_trade_destinations`, `get_gp_advisor` | `unit_action` (civilians, Great People) | — |
| **DOCTRINE** | `get_tech_civics`, `get_policies`, `get_dedications`, `get_great_people`, `get_pantheon_beliefs`, `get_religion_beliefs` | `set_research`, `set_policies`, `choose_dedication`, `recruit_great_person`, `patronize_great_person`, `reject_great_person`, `choose_pantheon`, `found_religion` | `change_government` outside a free turn |
| **DIPLO** | `get_trade_options`, `get_city_states`, `get_world_congress` | `respond_to_diplomacy`, `respond_to_trade`, `propose_trade` (test), `send_diplomatic_action` (delegation, embassy, friendship, open borders), `send_envoy`, `queue_wc_votes` | `propose_trade` (send) giving needed strategic resources or >25% treasury (civ6-mcp can't offer a city; if your fork adds an `offer_…city…` argument it is gated too); `respond_to_trade` accepting a deal that takes a city |
| **OCCUPY** | `get_governors` | `city_action` keep, `appoint_governor`, `assign_governor`, `promote_governor` | — |
| **Nobody by default** | — | — | `run_lua` (the orchestrator's one fixed read-only query aside; any other snippet must be human-tested and COMMAND-approved) |

## Running on local models (M2 Pro, 16 GB)

- **Context budget per agent call.** Each call gets its prompt, only its Field Manual sections, only its slice of `war_state`, its tool schemas, and tool results. Run `--dry-run` to see the numbers: in lean mode every agent is roughly 3.5k–10k tokens before the briefing and tool results. Tool results are cut at `tool_result_chars`. Prefer `get_map_area` radius 2–3; radius 4 output gets large.
- **Invalid reports.** On invalid JSON the orchestrator asks once more; if the step budget runs out it asks for the report with no tools; after that it logs to `tooling` and moves on. Units nobody moved get skipped at end of turn.
- **Lean mode (default).** Eleven agents is a lot of calls per turn on local hardware. `lean_mode = true` merges them into these groups; `--full` runs all eleven:
  - COMMAND + DIPLO
  - MILITARY = GUARD + INTEL + FIELD (all armies)
  - ECONOMY = SUPPLY + WORKS
  - DOCTRINE alone (it runs rarely, and merging it made ECONOMY 35 tools)
  - OCCUPY, NAVY and AIR alone. Each only runs once it has something to do: a capture, a warship, an aircraft.

  A merged agent gets the member prompts concatenated, the union of their tools, and replies with one JSON object holding a report per post.

  **Lean mode has no second check on diplomacy.** COMMAND and DIPLO are one agent, so the model that proposes a trade, an alliance, a war or giving up a city also approves it. This is accepted for the early stages, with `allow_war = false` (the default in `cadre.example.toml`), which blocks war and denouncements in every mode. Before Stage 3, either run `--full` or add code checks in front of COMMAND's own calls (gaps G6 to G9).

## Tooling gaps in civ6-mcp (as of the current repo)

These actions matter for domination but have no tool. `unit_action` supports: move, attack, fortify, skip, found_city, improve, repair, remove_improvement, remove_feature, build_route, automate, heal, alert, sleep, delete, trade_route, activate, sacrifice_charges, teleport, spread_religion.

| Missing | Why it matters | Likely Lua API to wrap [verify] |
|---|---|---|
| **Pillage** | Plunder yields; crippling enemy economy and resources | `UnitOperationTypes.PILLAGE` |
| **Form Corps / Army / Fleet / Armada** | +10 / +17 CS from the Industrial era on (§4) | `UnitCommandTypes.FORM_CORPS`, `FORM_ARMY` |
| **Escort formation** | Linking a civilian or support unit with a military unit so they move together | a formation/link command |
| **Levy city-state military** | Instant army from a suzerainty | city-state levy call |
| **Air rebase / patrol** | Fighters can't be deployed on patrol | `UnitOperationTypes.REBASE`, `DEPLOY` |
| **WMD strike** | Nuclear option | `UnitOperationTypes.WMD_STRIKE` |

The safe route is to add these to your fork of civ6-mcp as proper tools (it's the same pattern as the existing `unit_action` Lua builders in `src/civ_mcp/lua/units.py`), test each by hand in a save, then give them to the right agent. **Don't let an agent write Lua for these at runtime.**

Also check early: whether Battering Rams and Siege Towers take effect when stacked with or adjacent to the attacking melee unit, and whether naval melee can capture coastal cities in this ruleset. The manual contradicts itself on the latter (p.60 vs p.102).

## Manual vs. Gathering Storm

The manual is base game. Gathering Storm changes several things these agents rely on:
- **Strategic resources** are stockpiles with build costs and per-turn upkeep. The manual's "2, or 1 with an Encampment" rule is out of date.
- **Grievances** replace the warmonger score.
- **Loyalty, governors, and casus belli war types** come from Rise & Fall/Gathering Storm.
- **Diplomatic victory and the World Congress** are new, and so are emergencies.

The agents read requirements from tool output instead of the manual wherever these differ.

## Suggested build order

1. **Test bed:** civ6-mcp's scenario **B "Snowflake"**: Korea, small map, King difficulty, Quick speed, **domination is the only victory type enabled.** It's exactly this cadre's problem.
2. **Stage 1 — Lean mode, BUILD only, 30 turns** (`allow_war = false` in the config blocks every denouncement and declaration in code). Pass when: no civilian lost, capital walls up, 4 cities, gold never negative.
3. **Stage 2 — Add live fire:** INTEL + FIELD clear barbarian camps. Pass when: camps cleared within 5 turns of discovery, no ranged or siege unit lost to melee.
4. **Stage 3 — First war.** Check: the declare-on-N, attack-on-N+1 handling; siege fire before melee; the capture; OCCUPY's keep; loyalty over the next 10 turns.
5. **Stage 4 — Full cadre**, all eleven agents, through to the second capital.

Every failure is a lesson for the next run. Add it to `war_state.lessons` and, if it's general, to Field Manual §9.
