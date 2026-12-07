"""Run the same problem with several teams and tabulate what happened.

A bounded experiment on real agents: it uses the workspace's configured logins and model
allowance. Each team is one Solve run with identical budgets, so the seats are the only
variable. The table reports observations (outcome, calls, tokens, time); it is not a score.

    python scripts/compare_teams.py --prompt "Prove ..." --team codex-a --team codex-a,codex-a
    python scripts/compare_teams.py --problem odd-sum --team codex-a --team codex-a,api --minutes 30
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from matharcs.config import load_config
from matharcs.models import Workflow, now
from matharcs.runtime.orchestrator import Orchestrator, problem_from_text
from matharcs.storage.core import Store
from matharcs.telemetry.metrics import run_metrics


def compare(engine: Orchestrator, config, problem, teams: list[list[str]], *, supervisor=None,
            model=None, reasoning_effort=None) -> list[dict]:
    """One Solve run per team, in order. Returns one comparable row per run."""
    rows = []
    for seats in teams:
        run = engine.create(config, problem, workflow=Workflow.SOLVE, agents=seats,
                            supervisor=supervisor, model=model, reasoning_effort=reasoning_effort)
        run = engine.drive(run.id)
        metrics = run_metrics(run)
        rows.append({
            "run_id": run.id, "team": seats, "state": run.state.value, "outcome": run.stop_reason,
            "accepted_candidate_id": run.native.solve_team.campaign.accepted_candidate_id,
            "candidates": len(run.candidates), "model_calls": run.iteration,
            "elapsed_seconds": round(run.elapsed_seconds, 1),
            "input_tokens": run.usage.input_tokens, "output_tokens": run.usage.output_tokens,
            "unmeasured_calls": run.usage.unknown_calls,
            "supervisor_reviews": metrics["supervisor_reviews"],
        })
    return rows


def table(rows: list[dict]) -> str:
    lines = ["| Team | Run | State | Accepted | Candidates | Calls | Tokens in / out | Active time |",
             "|---|---|---|---|---|---|---|---|"]
    for row in rows:
        lines.append(
            f"| {', '.join(row['team'])} | {row['run_id']} | {row['state']} | "
            f"{'yes' if row['accepted_candidate_id'] else 'no'} | {row['candidates']} | "
            f"{row['model_calls']} | {row['input_tokens']} / {row['output_tokens']} | "
            f"{row['elapsed_seconds'] / 60:.1f} min |"
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path("."), help="workspace root")
    parser.add_argument("--config", type=Path, default=None)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--prompt", help="the problem, in your own words")
    source.add_argument("--problem", help="a saved problem ID")
    parser.add_argument("--team", action="append", required=True, metavar="A,B,...",
                        help="seats as pool agent IDs; give --team once per configuration")
    parser.add_argument("--supervisor", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--reasoning-effort", default=None)
    parser.add_argument("--minutes", type=float, default=None, help="time budget of EACH run")
    parser.add_argument("--max-calls", type=int, default=None)
    args = parser.parse_args()

    root = args.root.resolve()
    store, config = Store(root), load_config(root, args.config)
    if args.minutes is not None:
        config.budget.max_wall_time_minutes = args.minutes
    if args.max_calls is not None:
        config.budget.max_iterations = args.max_calls
    problem = (store.load_problem(args.problem) if args.problem
               else store.save_problem(problem_from_text(args.prompt)))
    teams = [[seat.strip() for seat in team.split(",") if seat.strip()] for team in args.team]
    rows = compare(Orchestrator(store), config, problem, teams, supervisor=args.supervisor,
                   model=args.model, reasoning_effort=args.reasoning_effort)
    print(table(rows))
    stamp = now()[:19].replace(":", "").replace("-", "")
    output = store.internal / "experiments" / f"compare-{stamp}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"problem": problem.id, "budget": config.budget.model_dump(mode="json"),
                                  "rows": rows}, ensure_ascii=False, indent=2) + "\n")
    print(f"\nSaved: {output}")


if __name__ == "__main__":
    main()
