#!/usr/bin/env python3
"""
Turn the orchestrator's journal (logs/[game_id/]turn_NNNN.jsonl) into a readable game history.

  python chronicle.py logs/game_01                    # -> logs/game_01/chronicle.md
  python chronicle.py logs/game_01 --detail           # also every tool call and the model's own words
  python chronicle.py logs/game_01 --turns 40-60      # one stretch of the game
  python chronicle.py logs/game_01 --csv metrics.csv  # one row per turn, for charts

Reads only the journal, so it works on a finished game, a crashed one, or one still running.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path

READ_TOOLS_PREFIX = ("get_", "list_")


def load(log_dir: Path) -> dict[int, list[dict]]:
    turns: dict[int, list[dict]] = {}
    for f in sorted(log_dir.glob("turn_*.jsonl")):
        for line in f.read_text().splitlines():
            if line.strip():
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                turns.setdefault(e.get("turn", 0), []).append(e)
    return turns  # the journal is append-only, so file order is the order things happened


def split_runs(events: list[dict]) -> list[list[dict]]:
    """A turn replayed after a restart holds several runs; `seq` starts again at 1 in each."""
    runs: list[list[dict]] = []
    prev = None
    for e in events:
        seq = e.get("seq", 0)
        if prev is None or seq < prev:
            runs.append([])
        runs[-1].append(e)
        prev = seq
    return runs


def first(events: list[dict], name: str) -> dict | None:
    return next((e for e in events if e["event"] == name), None)


def last(events: list[dict], name: str) -> dict | None:
    return first(events[::-1], name)


def num(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text or "")
    return float(m.group(1)) if m else None


def short(x, n=160) -> str:
    s = x if isinstance(x, str) else json.dumps(x, default=str)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def turn_metrics(turn: int, evs: list[dict]) -> dict:
    runs = split_runs(evs)
    start, end = last(evs, "turn_start"), last(runs[-1], "turn_end")
    ov = (start or {}).get("overview", "")
    calls = [e for e in evs if e["event"] == "call"]
    return {
        "turn": turn,
        "runs": len(runs),
        "posture": (end or start or {}).get("posture", ""),
        "gold": num(r"Gold: (-?\d+)", ov),
        "gold_per_turn": num(r"Gold: -?\d+ \(([+-]\d+)/turn\)", ov),
        "score": num(r"Score:?\s*(\d+)", ov),          # [verify] against your overview's wording
        "units": sum((end or {}).get("units_by_role", {}).values()) if end else None,
        "units_gained": sum(e["event"] == "roster_add" for e in evs),
        "units_lost": sum(e["event"] == "roster_remove" for e in evs),
        "actions": sum(not c["tool"].startswith(READ_TOOLS_PREFIX) for c in calls),
        "denied": sum(e["event"] == "denied" for e in evs),
        "gated": sum(e["event"] == "gated" for e in evs),
        "tooling": sum(e["event"] == "tooling" for e in evs),
        "advanced": (end or {}).get("advanced"),
        "seconds": round(sum(r[-1]["t"] - r[0]["t"] for r in runs)),
    }


def render_turn(turn: int, evs: list[dict], detail: bool) -> list[str]:
    out = [f"## Turn {turn}"]
    m = turn_metrics(turn, evs)
    bits = [f"posture **{m['posture']}**"]
    if m["gold"] is not None:
        bits.append(f"gold {m['gold']:.0f} ({m['gold_per_turn']:+.0f}/turn)" if m["gold_per_turn"] is not None
                    else f"gold {m['gold']:.0f}")
    if m["units"] is not None:
        bits.append(f"{m['units']} units")
    bits.append(f"{m['actions']} actions, {m['seconds']}s")
    out.append(", ".join(bits) + ".")

    if m["runs"] > 1:
        out.append(f"- **Played {m['runs']} times** (restarted mid-turn): the lists below cover every run, "
                   "so an action may appear twice.")

    end = last(evs, "turn_end")
    for d in (end or {}).get("decisions", []):
        out.append(f"- **Decision ({d.get('agent')}):** {d.get('action')}"
                   + (f" — {d['reason']}" if d.get("reason") else ""))

    adds = Counter(e["type"] for e in evs if e["event"] == "roster_add")
    lost = Counter(e.get("type", "?") for e in evs if e["event"] == "roster_remove")
    if adds:
        out.append("- **New units:** " + ", ".join(f"{t.removeprefix('UNIT_')} ×{n}" for t, n in adds.items()))
    if lost:
        out.append("- **Units gone:** " + ", ".join(f"{t.removeprefix('UNIT_')} ×{n}" for t, n in lost.items()))

    key_calls = [e for e in evs if e["event"] == "call" and e["tool"] in (
        "send_diplomatic_action", "propose_peace", "form_alliance", "city_action", "change_government",
        "found_religion", "choose_pantheon", "propose_trade", "respond_to_trade")]
    for c in key_calls:
        out.append(f"- **{c['agent']} → {c['tool']}** {short(c['args'], 120)}: {short(c.get('result', ''), 140)}")
    for g in (e for e in evs if e["event"] == "gated"):
        out.append(f"- *Held for COMMAND:* {g['agent']} {g['tool']} {short(g['args'], 100)} ({g['request']})")

    diary = (last(evs, "diary") or {}).get("diary")
    if diary:
        for k in ("strategic", "tactical", "hypothesis"):
            v = diary.get(k, "")
            if v and not v.startswith(("Routine turn", "No new hypothesis", "Posture ")):
                out.append(f"- *{k.capitalize()}:* {short(v, 400)}")
    for t in (e for e in evs if e["event"] == "tooling"):
        out.append(f"- *Tooling:* {short(t['note'], 200)}")

    if detail:
        out.append("\n<details><summary>Full log</summary>\n")
        starts = {id(r[0]): n for n, r in enumerate(split_runs(evs), 1)} if m["runs"] > 1 else {}
        for e in evs:
            ev = e["event"]
            if id(e) in starts:
                out.append(f"\n**Run {starts[id(e)]}**\n")
            if ev == "llm_step":
                if e.get("content"):
                    out.append(f"- `{e['agent']}` says: {short(e['content'], 300)}")
                for tc in e.get("tool_calls", []):
                    out.append(f"- `{e['agent']}` calls {tc['name']} {short(tc['arguments'], 150)}")
            elif ev == "call":
                out.append(f"  - ↳ {e['tool']}: {short(e.get('result', ''), 200)}")
            elif ev == "denied":
                out.append(f"  - ✗ denied {e['tool']}: {e['reason']}")
            elif ev == "report":
                out.append(f"- `{e['agent']}` report: {short(e['report'], 300)}")
        out.append("\n</details>")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log_dir")
    ap.add_argument("--out")
    ap.add_argument("--detail", action="store_true")
    ap.add_argument("--turns", help="range like 40-60")
    ap.add_argument("--csv")
    a = ap.parse_args()
    log_dir = Path(a.log_dir)
    turns = load(log_dir)
    if not turns:
        raise SystemExit(f"no turn_*.jsonl files in {log_dir}")
    keys = sorted(turns)
    if a.turns:
        lo, _, hi = a.turns.partition("-")
        keys = [t for t in keys if int(lo) <= t <= int(hi or lo)]

    lines = [f"# Game history: {log_dir.name}", ""]
    postures = [(t, turn_metrics(t, turns[t])["posture"]) for t in keys]
    changes = [f"T{t} {p}" for i, (t, p) in enumerate(postures) if p and (i == 0 or p != postures[i - 1][1])]
    lines += [f"Turns {keys[0]}–{keys[-1]}. Posture timeline: {' → '.join(changes)}.", ""]
    for t in keys:
        lines += render_turn(t, turns[t], a.detail) + [""]
    ends = [e for t in keys for e in turns[t] if e["event"] in ("run_end", "mcp_diary")]
    for e in ends:
        if e["event"] == "run_end":
            lines.append(f"**Run ended (turn {e['turn']}):** {e['reason']} {e.get('error', '')}".rstrip())
        elif e.get("text"):
            lines += ["", "## civ6-mcp diary", "", "```", e["text"][:20000], "```"]

    out = Path(a.out) if a.out else log_dir / "chronicle.md"
    out.write_text("\n".join(lines) + "\n")
    print(f"wrote {out} ({len(keys)} turns)")
    if a.csv:
        rows = [turn_metrics(t, turns[t]) for t in keys]
        with open(a.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        print(f"wrote {a.csv}")


if __name__ == "__main__":
    main()
