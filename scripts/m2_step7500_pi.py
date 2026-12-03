"""Export both policy traces already scored by the locked official PI simulator."""

import argparse
import csv
import hashlib
import json
import os
import sys
from pathlib import Path


def load(path):
    return json.loads(path.read_bytes())


def write_csv(path, columns, rows):
    pending = path.with_suffix(".partial")
    with pending.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(columns)
        writer.writerows(rows)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def replay(directory, model):
    lock_path = Path(__file__).resolve().parents[1] / "configs/benchmarks/sources.v1.lock.json"
    lock_bytes = lock_path.read_bytes()
    manifest = load(directory.parent / "run_manifest.json")
    if hashlib.sha256(lock_bytes).hexdigest() != manifest["identity"]["sources_lock_sha256"]:
        raise ValueError("The saved PI results use a different benchmark sources lock")
    source = json.loads(lock_bytes)["benchmarks"]["pi_round2_full"]
    decisions, questions = source["expected_rows"], source["expected_questions"]

    replay_dir = directory / "replay"
    track_dir = replay_dir / "rounds/round2/full"
    sys.path.insert(0, str(replay_dir))
    from arena.simulate import OFFICIAL_MIN_P, OFFICIAL_POLICY, Track

    track = Track(track_dir)
    summary_path = track_dir / "summary.json"
    summary = load(summary_path)
    official_metrics = load(directory / "metrics.json")
    if (len(track.dps), len(track.ans[model]), official_metrics["success"], official_metrics["questions"]) != (
            decisions, decisions, decisions, questions):
        raise ValueError(f"PI needs the complete {decisions} saved decisions and {questions} questions")
    with (track_dir / "equity_curves.csv").open(encoding="utf-8", newline="") as stream:
        all_equity = list(csv.DictReader(stream))
    with (track_dir / "official_actions.csv").open(encoding="utf-8", newline="") as stream:
        official_actions = list(csv.DictReader(stream))
    with (track_dir / "official_equity.csv").open(encoding="utf-8", newline="") as stream:
        official_equity = list(csv.DictReader(stream))
    outputs = {}
    for policy, threshold in ((OFFICIAL_POLICY, OFFICIAL_MIN_P), ("pick", 0.0)):
        name = f"{model} [{policy}]"
        metrics = next(row for row in summary["results"] if row["name"] == name)
        equity = [(row["mark"], row[name]) for row in all_equity]
        actions = []
        for index, decision in enumerate(track.dps):
            answer = track.ans[model][decision["i"]]
            pick = answer["best_new_long"]
            actions.append((decision["i"], decision["t"], str(track.marks[index]), pick["choice"],
                            pick["probabilities"][pick["choice"]], answer["regime_risk"]["score"],
                            track.policy(model, index, threshold)))
        if len(equity) != decisions + 1 or float(equity[-1][1]) != metrics["final_usd"]:
            raise ValueError(f"Incomplete PI equity curve for {policy}")
        if policy == OFFICIAL_POLICY:
            if (any(official_metrics[key] != metrics[key] for key in ("final_usd", "return_pct", "max_drawdown_pct"))
                    or [row["target_position"] for row in official_actions] != [row[-1] for row in actions]
                    or [(row["mark"], float(row["equity_usd"])) for row in official_equity]
                    != [(mark, float(equity_value)) for mark, equity_value in equity]):
                raise ValueError("Primary official replay differs from the frozen benchmark output")
        else:
            write_csv(track_dir / "pick_equity.csv", ["mark", "equity_usd"], equity)
            write_csv(track_dir / "pick_actions.csv", ["i", "t", "fill_mark", "choice", "choice_probability",
                                                       "regime_score", "target_position"], actions)
        outputs[policy] = {"min_pick_probability": threshold, "equity_marks": len(equity), **metrics}
    index = {"schema": "kurumi-pi-two-frozen-policies-v1", "model": model, "round": "round2/full",
             "decisions": decisions, "questions": questions, "policies": outputs,
             "files_sha256": {name: hashlib.sha256((track_dir / name).read_bytes()).hexdigest()
                              for name in ("summary.json", "official_actions.csv", "official_equity.csv",
                                           "pick_actions.csv", "pick_equity.csv", f"answers_{model}.jsonl")}}
    path = track_dir / "policies.json"
    pending = path.with_suffix(".partial")
    with pending.open("w", encoding="utf-8") as stream:
        json.dump(index, stream, indent=2, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)
    print(json.dumps(index), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    replay(args.directory.resolve(), args.model)
