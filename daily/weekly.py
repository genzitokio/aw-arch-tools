#!/usr/bin/env python3
"""aw-weekly — multi-day activity, Deep Work, AI leverage, and hourly heatmap report.

Usage:
    ./weekly.py                   # last 7 days ending today
    ./weekly.py --days 14         # last 14 days
    ./weekly.py --end 2026-11-28  # 7 days ending on a specific date
    ./weekly.py --json            # machine-readable JSON
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, time as dtime, timedelta, timezone
import json
from pathlib import Path
import sys

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import daily as dmod  # noqa: E402
from daily import C, bar, fmt_dur, fmt_tokens  # noqa: E402


def build_period_summary(days: list[date]) -> dict:
    """Aggregate daily metrics across the requested calendar dates."""
    daily_rows: list[dict] = []
    tot_active = tot_prod = tot_dist = tot_deep = tot_deep_blocks = 0
    tot_switches = 0
    tot_ai_compute = tot_ai_tokens = tot_ai_turns = tot_ai_tools = tot_ai_subs = 0
    tot_commits = 0
    longest_focus = 0
    focus_scores: list[int] = []

    proj_secs: Counter = Counter()
    proj_commits: Counter = Counter()
    proj_ai_secs: Counter = Counter()
    proj_ai_tokens: Counter = Counter()
    agent_compute: Counter = Counter()
    agent_tokens: Counter = Counter()
    agent_turns: Counter = Counter()
    model_tokens: Counter = Counter()
    model_turns: Counter = Counter()
    model_tools: Counter = Counter()
    hour_prod: Counter = Counter()
    hour_dist: Counter = Counter()
    trig_counts: Counter = Counter()
    trig_secs: Counter = Counter()

    for day in days:
        day_start_local = datetime.combine(day, dtime.min).astimezone(dmod.LOCAL_TZ)
        day_end_local = day_start_local + timedelta(days=1)
        day_start_utc = day_start_local.astimezone(timezone.utc)
        day_end_utc = day_end_local.astimezone(timezone.utc)

        we = dmod.fetch_events(dmod.WINDOW, day_start_local, day_end_local)
        afk = (
            [dict(e, _afk_source="awatcher") for e in dmod.fetch_events(dmod.AFK, day_start_local, day_end_local)]
            + [dict(e, _afk_source="input") for e in dmod.fetch_events(dmod.AFK_INPUT, day_start_local, day_end_local)]
        )
        ch = dmod.dedup_events(dmod.fetch_events(dmod.CHROME, day_start_local, day_end_local), ("url",))
        cc = dmod.fetch_cc_events(day_start_local, day_end_local)
        agg = dmod.aggregate_proportional(we, ch, cc, afk, day_start_utc, day_end_utc)
        ai = dmod.ai_usage_for_day(day, agg["active_seconds"])
        commits = dmod.git_commits_for_day(day)

        focus = agg["focus"]
        day_commits = sum(len(items) for items in commits.values())
        tot_commits += day_commits
        for proj, items in commits.items():
            proj_commits[proj] += len(items)

        tot_active += agg["active_seconds"]
        tot_prod += agg["productive_seconds"]
        tot_dist += agg["distraction_seconds"]
        tot_deep += focus["deep_work_seconds"]
        tot_deep_blocks += focus["deep_work_blocks_count"]
        tot_switches += focus["project_switches"]
        longest_focus = max(longest_focus, focus["longest_focus_seconds"])
        if focus["focus_score"] is not None:
            focus_scores.append(focus["focus_score"])

        tot_ai_compute += ai["total_compute_seconds"]
        tot_ai_tokens += ai["total_tokens"]
        tot_ai_turns += ai["turns"]
        tot_ai_tools += ai.get("tool_calls", 0)
        tot_ai_subs += ai["subagent_sessions"]

        proj_secs += agg["by_project"]
        for ag, st in ai["by_agent"].items():
            agent_compute[ag] += st["compute_seconds"]
            agent_tokens[ag] += st["total_tokens"]
            agent_turns[ag] += st["turns"]
        for pr, st in ai["by_project"].items():
            proj_ai_secs[pr] += st["compute_seconds"]
            proj_ai_tokens[pr] += st["total_tokens"]
        for mname, mst in (ai.get("by_model") or {}).items():
            model_tokens[mname] += mst["total_tokens"]
            model_turns[mname] += mst["turns"]
            model_tools[mname] += mst["tool_calls"]

        for b in agg["blocks"]:
            h = b["start"].astimezone(dmod.LOCAL_TZ).hour
            if b["distraction"]:
                hour_dist[h] += b["seconds"]
            else:
                hour_prod[h] += b["seconds"]

        for tr in focus["distraction_triggers"]:
            k = (tr["from"], tr["to"])
            trig_counts[k] += tr["count"]
            trig_secs[k] += tr["seconds"]

        top_proj = ""
        for p, s in agg["by_project"].most_common():
            if p not in ("Other", "Distraction"):
                top_proj = f"{p} {fmt_dur(s)}"
                break
        if not top_proj and agg["by_project"]:
            p, s = agg["by_project"].most_common(1)[0]
            top_proj = f"{p} {fmt_dur(s)}"

        daily_rows.append({
            "date": day.isoformat(),
            "weekday": day.strftime("%a"),
            "active_seconds": agg["active_seconds"],
            "productive_seconds": agg["productive_seconds"],
            "distraction_seconds": agg["distraction_seconds"],
            "deep_work_seconds": focus["deep_work_seconds"],
            "deep_work_blocks": focus["deep_work_blocks_count"],
            "focus_score": focus["focus_score"],
            "switches_per_hour": focus["switches_per_hour"],
            "ai_compute_seconds": ai["total_compute_seconds"],
            "ai_leverage": ai["leverage_ratio"],
            "ai_tokens": ai["total_tokens"],
            "commits": day_commits,
            "top_project": top_proj,
        })

    active_days = sum(1 for row in daily_rows if row["active_seconds"] >= 300)
    avg_focus = int(round(sum(focus_scores) / len(focus_scores))) if focus_scores else None
    avg_sw_h = round(tot_switches / (tot_active / 3600.0), 1) if tot_active >= 300 else 0.0
    leverage = round(tot_ai_compute / tot_active, 2) if tot_active >= 60 else 0.0

    triggers = [
        {"from": src, "to": dst, "count": cnt, "seconds": int(round(trig_secs[(src, dst)]))}
        for (src, dst), cnt in sorted(trig_counts.items(), key=lambda kv: (-trig_secs[kv[0]], -kv[1]))[:8]
    ]

    hourly = [
        {
            "hour": h,
            "productive_seconds": int(round(hour_prod[h])),
            "distraction_seconds": int(round(hour_dist[h])),
        }
        for h in range(24)
        if hour_prod[h] >= 60 or hour_dist[h] >= 60
    ]

    projects = [
        {
            "name": name,
            "seconds": secs,
            "commits": proj_commits[name],
            "ai_compute_seconds": proj_ai_secs[name],
            "ai_tokens": proj_ai_tokens[name],
        }
        for name, secs in proj_secs.most_common()
    ]

    agents = [
        {
            "name": ag,
            "compute_seconds": agent_compute[ag],
            "turns": agent_turns[ag],
            "total_tokens": agent_tokens[ag],
        }
        for ag, _ in agent_compute.most_common()
    ]

    models = [
        {
            "name": mname,
            "turns": model_turns[mname],
            "tool_calls": model_tools[mname],
            "total_tokens": model_tokens[mname],
        }
        for mname, _ in model_tokens.most_common()
    ]

    return {
        "start_date": days[0].isoformat(),
        "end_date": days[-1].isoformat(),
        "days_requested": len(days),
        "active_days": active_days,
        "totals": {
            "active_seconds": tot_active,
            "productive_seconds": tot_prod,
            "distraction_seconds": tot_dist,
            "deep_work_seconds": tot_deep,
            "deep_work_blocks": tot_deep_blocks,
            "longest_focus_seconds": longest_focus,
            "avg_focus_score": avg_focus,
            "switches_per_hour": avg_sw_h,
            "ai_compute_seconds": tot_ai_compute,
            "ai_leverage": leverage,
            "ai_tokens": tot_ai_tokens,
            "ai_turns": tot_ai_turns,
            "ai_tool_calls": tot_ai_tools,
            "ai_subagent_sessions": tot_ai_subs,
            "commits": tot_commits,
        },
        "days": daily_rows,
        "projects": projects,
        "agents": agents,
        "models": models,
        "hourly": hourly,
        "distraction_triggers": triggers,
    }


def render_weekly(summary: dict) -> str:
    t = summary["totals"]
    lines: list[str] = []
    lines.append(
        f"{C.bold}=== {summary['start_date']} .. {summary['end_date']} "
        f"({summary['active_days']}/{summary['days_requested']} active days) ==={C.reset}"
    )
    prod_pct = int(round(100.0 * t["productive_seconds"] / t["active_seconds"])) if t["active_seconds"] else 0
    score_s = f"{t['avg_focus_score']}/100" if t["avg_focus_score"] is not None else "N/A"
    lines.append(
        f"active {C.cyan}{fmt_dur(t['active_seconds'])}{C.reset}  "
        f"productive {C.green}{fmt_dur(t['productive_seconds'])}{C.reset} ({prod_pct}%)  "
        f"distraction {C.red}{fmt_dur(t['distraction_seconds'])}{C.reset}  "
        f"commits {C.yellow}{t['commits']}{C.reset}"
    )
    lines.append(
        f"focus avg {C.cyan}{score_s}{C.reset}  "
        f"deep {C.green}{fmt_dur(t['deep_work_seconds'])}{C.reset} ({t['deep_work_blocks']}x, longest {fmt_dur(t['longest_focus_seconds'])})  "
        f"switches {t['switches_per_hour']:.1f}/h"
    )
    if t["ai_compute_seconds"] > 0 or t["ai_tokens"] > 0:
        lines.append(
            f"ai compute {C.magenta}{fmt_dur(t['ai_compute_seconds'])}{C.reset} "
            f"({t['ai_leverage']:.2f}x human)  "
            f"turns {t['ai_turns']}  subagents {t['ai_subagent_sessions']}  "
            f"tokens {fmt_tokens(t['ai_tokens'])}"
        )
    lines.append("")

    # Per-day table
    lines.append(f"{C.bold}=== by day ==={C.reset}")
    lines.append(
        f"  {'date':<14} {'active':>7} {'prod':>7} {'dist':>6} {'deep':>6} "
        f"{'foc':>4} {'sw/h':>5} {'ai':>7} {'git':>3}  top project"
    )
    for row in summary["days"]:
        foc = f"{row['focus_score']:>3}" if row["focus_score"] is not None else "  -"
        ai_s = f"{row['ai_leverage']:.1f}x" if row["ai_compute_seconds"] else "-"
        lines.append(
            f"  {row['date']} {row['weekday']} "
            f"{fmt_dur(row['active_seconds']):>7} "
            f"{fmt_dur(row['productive_seconds']):>7} "
            f"{fmt_dur(row['distraction_seconds']):>6} "
            f"{fmt_dur(row['deep_work_seconds']):>6} "
            f"{foc:>4} {row['switches_per_hour']:>5.1f} {ai_s:>7} "
            f"{row['commits']:>3}  {row['top_project']}"
        )
    lines.append("")

    # Projects
    if summary["projects"]:
        lines.append(f"{C.bold}=== projects ==={C.reset}")
        total_p = sum(p["seconds"] for p in summary["projects"])
        for p in summary["projects"][:12]:
            frac = p["seconds"] / total_p if total_p else 0
            color = C.red if p["name"] == "Distraction" else (C.gray if p["name"] == "Other" else C.green)
            extras = []
            if p["commits"]:
                extras.append(f"git {p['commits']}")
            if p["ai_compute_seconds"]:
                extras.append(f"ai {fmt_dur(p['ai_compute_seconds'])} / {fmt_tokens(p['ai_tokens'])}")
            extra_s = f"  ({', '.join(extras)})" if extras else ""
            lines.append(
                f"  {color}{p['name']:<22}{C.reset} {fmt_dur(p['seconds']):>7}  "
                f"{bar(frac, width=18)}{extra_s}"
            )
        lines.append("")

    # Agents & Models
    if summary["agents"]:
        lines.append(f"{C.bold}=== ai agents ==={C.reset}")
        for ag in summary["agents"]:
            lines.append(
                f"  {ag['name']:<14} {fmt_dur(ag['compute_seconds']):>7}  "
                f"turns {ag['turns']:<5}  tokens {fmt_tokens(ag['total_tokens'])}"
            )
        for m in (summary.get("models") or [])[:6]:
            lines.append(
                f"    model {m['name']:<28}  turns {m['turns']:<5}  tools {m['tool_calls']:<6}  "
                f"tokens {fmt_tokens(m['total_tokens'])}"
            )
        lines.append("")

    # Hourly profile
    if summary["hourly"]:
        lines.append(f"{C.bold}=== hourly profile (prod vs dist) ==={C.reset}")
        max_h = max(h["productive_seconds"] + h["distraction_seconds"] for h in summary["hourly"]) or 1
        for h in summary["hourly"]:
            tot_h = h["productive_seconds"] + h["distraction_seconds"]
            p_len = int(round(20 * h["productive_seconds"] / max_h))
            d_len = int(round(20 * h["distraction_seconds"] / max_h))
            bar_s = f"{C.green}{'#' * p_len}{C.red}{'-' * d_len}{C.reset}"
            lines.append(
                f"  {h['hour']:02d}:00  {fmt_dur(tot_h):>7}  "
                f"(prod {fmt_dur(h['productive_seconds']):>6}, dist {fmt_dur(h['distraction_seconds']):>6})  {bar_s}"
            )
        lines.append("")

    # Distraction triggers
    if summary["distraction_triggers"]:
        lines.append(f"{C.bold}=== top distraction triggers ==={C.reset}")
        for tr in summary["distraction_triggers"]:
            lines.append(
                f"  {tr['from']} -> {C.red}{tr['to']}{C.reset}  "
                f"{tr['count']}x ({fmt_dur(tr['seconds'])})"
            )
        lines.append("")

    return "\n".join(lines).rstrip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=lambda v: max(1, int(v)), default=7, help="number of days (default 7)")
    ap.add_argument("--end", type=str, default=None, help="end date YYYY-MM-DD (default today)")
    ap.add_argument("--json", action="store_true", help="machine-readable JSON")
    ap.add_argument("--no-color", action="store_true")
    args = ap.parse_args()

    if args.no_color or args.json or not sys.stdout.isatty():
        dmod.disable_color()

    (dmod.DISTRACTION_DOMAINS, dmod.DISTRACTION_WHITELIST, dmod.DISTRACTION_APPS,
     dmod.DISTRACTION_APP_WHITELIST, dmod.CHROME_HOST_PROJECT) = dmod.load_categories_config()

    if args.end:
        try:
            end_day = date.fromisoformat(args.end)
        except ValueError as e:
            ap.error(f"--end: {e} (expected YYYY-MM-DD)")
    else:
        end_day = datetime.now(dmod.LOCAL_TZ).date()

    days = [end_day - timedelta(days=offset) for offset in range(args.days - 1, -1, -1)]
    summary = build_period_summary(days)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(render_weekly(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
