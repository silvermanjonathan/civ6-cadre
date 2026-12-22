# FIELD MANUAL — Rules of War for the Domination Cadre

Every agent in the cadre loads the sections listed in its own prompt. Page numbers point to the Civ VI manual in this project. That manual covers the **base game**. The civ6-mcp server runs **Gathering Storm**, so rules the manual doesn't cover, or that Gathering Storm changed, are tagged **[GS]**. Anything tagged **[verify]** should be checked against tool output the first time it matters, and the finding written to the diary.

---

## §1 The only win condition we play for

- **Domination:** capture every other civilization's **original capital** and keep your own (p.147).
- An original capital **cannot be destroyed**, by razing or by nukes. Nukes can at most drop it to population 1 (p.147).
- If we lose our own original capital, we **cannot win** until we retake it. Holding it also blocks any rival's domination win (p.147).
- City-states don't count. They can't win and their cities aren't victory targets (p.146).
- **Tracker of record:** `get_victory_progress` → `capitals_held` shows, for each civ, whether it still holds its own original capital. Victory should fire when we hold ours and no rival holds theirs. If a third civ captures a rival's capital, treat that capital as **still a target** until the victory screen shows otherwise. The manual's wording ("capture all other civs' capitals") implies it must be ours. **[verify]**
- **We can lose by someone else winning first** (p.147). Science, culture, religious, diplomatic [GS] and score (turn limit) victories all end the game. Monitoring them is part of fighting a domination game.

## §2 War mechanics

| Rule | Detail | Source |
|---|---|---|
| Surprise war | Worst diplomatic penalty. It grows later in the game. | p.75, p.141 |
| Formal war | Denounce first, then declare. Smaller penalty. | p.76, p.141 |
| Casus belli | A justification that cuts the penalty further. [GS] The tool lists: HOLY, LIBERATION, RECONQUEST, PROTECTORATE, COLONIAL, TERRITORIAL. Only the ones `get_diplomacy` shows as available can be used. | p.76; civ6-mcp |
| Grievances | [GS] Grievances replace the base game's warmonger score. The penalty logic is the same: surprise > formal > casus belli, and razing is punished heavily. | [GS] |
| Combat sync | **Declare on turn N, attack on turn N+1.** The combat engine doesn't register the new war until the next turn. `NO_ENEMY` on turn N is expected. Don't reload over it. | civ6-mcp AGENTS.md |
| Borders | Before the Early Empire civic, units move freely. After it, entering territory without Open Borders is an act of war. | p.77, p.144 |
| Open Borders / Defensive Pact | Each lasts 30 turns. **A defensive pact is void if either member declares war on anyone.** Declaring war cancels our own pacts. | p.144 |
| Pacts against us | Attacking a civ that has a defensive pact brings the partner in automatically. | p.142 |
| Peace timing | No peace offer until 10 turns after war starts. No redeclaration on the same civ for 10 turns after peace. | p.145 |
| Per-turn deals | Per-turn gold deals between two civs become void when they go to war. | p.138 |
| City-states | A city-state always accepts peace unless its suzerain is at war with you. Declaring war on one wipes out all our envoys there. | p.127–128, p.145 |
| Suzerain | A city-state follows its suzerain into war and peace. The suzerain can levy its army for gold. | p.128 |

## §3 Units and stacking

- Classes (p.59–61): Recon, Melee, Ranged, Siege, Anti-Cavalry, Light Cavalry, Heavy Cavalry. Naval: Melee, Ranged, Raider, Carrier. Air: Fighter, Bomber.
- **Anti-cavalry** always gets a bonus vs light and heavy cavalry (p.59).
- **Cavalry ignores zone of control** and is the fastest land unit (p.59, p.72).
- **Stacking:** each tile holds at most one combat unit, one support unit and one civilian at end of turn (p.71, p.97). A unit can pass through a tile if it has the movement to complete the move.
- **Zone of control:** entering a tile adjacent to an enemy combat unit ends movement. Cavalry is exempt (p.72).
- **Movement:** open terrain costs 1, woods and rainforest 2, crossing a river 3. Hills cost 2 and stack with woods (civ6-mcp). A unit with its full movement can always move one tile (p.57).
- **Embarking:** after Shipbuilding. It uses all movement unless the unit starts in a coastal city or Harbor. **Embarked units can't fight and die to any warship** (p.73).
- **Civilians alone are captured**: Settlers and Builders go to the captor. Great People are sent home (p.58, p.78, p.135). Support units alone are destroyed (p.78).
- **Upgrades** cost gold, need the unit inside our territory, and [GS] need strategic resources (p.137).
- **Strategic resources:** the manual says 2 are needed to build (1 with an Encampment, Harbor or Aerodrome) (p.54). [GS] replaces this with stockpiles, per-unit costs, and per-turn upkeep for later units. **Read the real requirement from `get_city_production` and `get_empire_resources`. Don't use the manual's numbers.**
- **Barracks, Stables and Armory** grant starting XP to units built in that city (p.89).

## §4 Combat

**Always read the numbers first.** `get_units` lists each unit's valid targets. The `attack` response reports the estimate and result.

- Units have 100 HP. Damaged units hit weaker (p.78, p.88).
- **Melee:** both sides take damage. If the defender dies, the attacker moves into the tile and captures any civilians there. Most units spend all their movement attacking (p.80).
- **Ranged:** the attacker takes **no damage** and doesn't advance into the tile. Ranged units defend with their weaker melee strength, so adjacent melee kills them (p.81–82).
- **Line of sight:** mountains, hills and woods block sight past them. Units on hills see over blocking terrain unless the next tile is hills plus woods or rainforest. Mountains and natural wonders block all sight (p.33, p.82). Some ranged units fire indirectly using a friend's vision (p.33).
- **Siege units** (Catapult, Bombard, Artillery…) have a **Bombard** stat vs districts. Bombard is weak vs units. Plain ranged units are weak vs district defenses (p.79, p.153).
- **Siege units can't move and fire in the same turn** unless they have the Expert Crew promotion. Set up at range the turn before. [GS]
- **Naval ranged** has a bonus vs district defenses (p.60).
- **Flanking:** +2 for each friendly unit adjacent to the defender. **Support:** +2 for each friendly unit adjacent to our defender (civ6-mcp). Flanking is unlocked by the Military Tradition civic. [verify]
- **Terrain:** defenders on hills, woods or rainforest get about +3. Units in marsh take a penalty when attacked. **Attacking across a river is −5** (p.47–48, p.82).
- **Fortify:** about +4 defense, building over 2 turns. Lost if the unit moves or attacks. Mounted, naval, air and civilian units can't fortify (p.82–83; civ6-mcp).
- **Healing** requires a turn without acting. City 20 HP, friendly territory 15, neutral 10, enemy 5 (p.88). Naval units heal **only in friendly territory** (p.88). `heal` = fortify until healed.
- **XP** comes from surviving any combat round. XP from barbarians is capped. **Promoting uses the unit's turn**, so promote units that would otherwise wait (p.89).
- **Great General / Great Admiral:** +5 CS and +1 movement to land (or naval) units **within 2 tiles** (p.87–88, p.131). Keep it stacked with a combat unit. If an enemy enters its tile, it's lost or sent home. Retiring it uses its unique one-time ability. [GS] The bonus may apply only to units of its era or the one before. [verify]
- **Corps and Armies:** Nationalism unlocks Corps (2 units, +10 CS). Mobilization unlocks Armies (3 units). The manual lists the Army as "+7", which is +7 on top of the Corps, or +17 total [verify]. The highest unit's XP is kept. Fleets and Armadas are the naval versions (p.156). **civ6-mcp has no action for this. See the README, Tooling gaps.**

## §5 Cities: attacking and defending

| Fact | Consequence | Source |
|---|---|---|
| City strength comes from size, hills, walls and garrison | Capitals on hills with walls need siege | p.84 |
| **A city always defends at full strength, whatever its HP** | Melee attacks on a healthy city hurt us badly. Wear it down with ranged and siege first | p.84–85 |
| Walls give the city a ranged attack at full strength | Keep siege out of range until you can fire first, and rotate damaged units | p.86 |
| Walls add a separate outer-defense HP bar ([GS]: Ancient, Medieval, Renaissance levels) | Break the walls first. Plain ranged units barely scratch them | p.84; [GS] |
| City HP is 200 plus walls | Budget several turns of focused fire | p.84 |
| **Only a melee unit captures, by entering at 0 HP** | Ranged, siege and air can't capture. Naval melee *can* take coastal cities (p.60 vs p.102 contradict; [verify]) | p.85, p.102 |
| A city heals every turn if it has a **supply line** (any adjacent tile not in our ZOC) | **Encircle**: put ZOC on every adjacent tile to stop healing | p.86 |
| Wall repair needs production and 3 turns with no damage | **Hit the walls every turn**. A one-turn pause lets repairs begin | p.86 |
| A garrison adds strength and takes no damage, but dies when the city falls | Killing the city kills the garrison | p.85 |
| Battering Ram / Siege Tower | Support units that can't attack. Stack them with a melee unit next to the city. Rams work vs Ancient Walls; Towers vs Ancient and Medieval; neither vs Renaissance [GS] [verify] | p.78 |
| Capturing a city takes some of the owner's gold, and **all its wonders** | Capitals with wonders are high-value targets | p.138–139 |
| On capture: keep or raze. Razing is heavily penalized (p.103: warmongering ×3). You can't raze cities you founded, or any capital | Keep by default | p.103 |
| [GS] Captured cities have **Loyalty**. Low loyalty flips them to a Free City | A flipped captured capital is no longer ours | [GS]; `get_cities` shows loyalty |

**Defense:** garrison every city, build walls, and keep units *outside* the city so the enemy can't encircle it. Cities on hills get a bonus (p.102–103). A city with walls can fire every turn: `city_action(city_id,"attack",x,y)`, range 2.

## §6 Economy of war

- **Bankruptcy:** at 0 gold with negative income, each −10 gold costs −1 amenity. At −10 gold a unit is disbanded, at −20 two, and so on (p.138). **Gold never goes negative.**
- **Unit and building maintenance** is paid every turn (p.137).
- **Purchasing** buys an extra item immediately. The city keeps building its current item (p.96).
- **Changing production** keeps the progress on the old item, so switching to an emergency unit is free (p.97).
- **War weariness** cuts amenities. Losing units makes it worse, and it's worse in later eras (p.138). Short, decisive wars are cheaper than long grinds.
- **Amenities:** each luxury gives +1 to several cities. Unrest stops growth and spawns rebels (p.95).
- **Governments** swap free on the turn a civic completes, otherwise for gold. **Going back to an old government causes anarchy** (p.122). Policies also swap free when a civic unlocks something (p.123).
- **Theocracy** lets you buy land units with Faith (p.122).
- **Pillaging** gives plunder that scales with era. Air units get no plunder (p.116, p.154).

## §7 Terrain and vision (for planners)

- We always see our territory plus one tile beyond it. Most units see 2 tiles (p.33).
- **Pickets on hills** see over woods (p.33). Barbarian camps only spawn on tiles **nobody can see** (p.92).
- **Barbarian scouts that spot you go home and trigger a raid.** Kill scouts before they get back (p.92).
- Barbarian camps upgrade by era. Clear them fast: it pays gold and boosts Bronze Working (p.92; civ6-mcp).
- Barbarian ships destroy embarked units and siege coastal cities (p.92–93).

## §8 Air and strategic weapons (Modern era and later)

- Observation Balloon: artillery on the same or an adjacent tile gets +1 range. Only melee or aircraft can kill it (p.152).
- Fighters patrol a 1-tile radius and intercept. **One interception per interceptor per turn**, so stack interceptors over key targets. Anti-air auto-intercepts (p.153–154).
- Bombers can't dogfight. They must survive interceptors and AA, then hit districts. They pillage only at ≥50% HP (p.154).
- Aircraft heal only on a base, and only in a turn with no combat (p.154).
- Nuclear device: 1-tile radius. Thermonuclear: 2 tiles. Units in the blast take heavy damage, districts and improvements are pillaged, fallout does 50 damage per turn to units ending there. **Nukes can't destroy a city.** They need the Manhattan Project or Operation Ivy plus uranium (p.155–156).

## §9 Hard rules learned from past civ6-mcp agent games

These come from the repo's own devlogs. Each cost a real game.

1. **Never move a civilian without checking `get_map_area` radius 2 at the destination.** Escort it if any hostile is within 3 tiles. (Game 3: a captured settler delayed city 2 by 13 turns and led to elimination.)
2. **Walls in the capital early.** (Game 3: capital lost on turn 58 to a surprise war, with no walls.)
3. **Read every city's HP and wall HP every turn.** (Game 5: a barbarian naval siege went unnoticed for 10+ turns.)
4. **Never pull all garrisons out for an operation.** War can be declared on us any turn. (Game 5: a city fell right after the army was sent away to escort settlers.)
5. **Use the civ kit.** Unique units set the timing of the first war. (Game 3: Macedon's domination kit never used.)
6. **Don't start wars at bad strength ratios.** (Game 5: military 69 vs 113–182. No capital was ever reachable.)
7. **Captured cities flip without loyalty support.** (Game 3: a city flipped to Free Cities on turn 70.)

## §10 Glossary of postures

| Posture | Meaning |
|---|---|
| BUILD | No war planned within about 15 turns. Expand, build the economy, keep a defensive minimum. |
| MOBILIZE | A target is chosen. Build the strike force, stage it, and prepare the war declaration. |
| CAMPAIGN | At war with the target. Take the capital. |
| CONSOLIDATE | Capital taken or peace made. Heal, upgrade, secure loyalty, choose the next target. |
| DEFEND | We are attacked, or a city of ours is at RED threat. Survival comes before everything. |
