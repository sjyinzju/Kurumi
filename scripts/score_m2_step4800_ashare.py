"""Score the step 4800 ledger against the published A-share v1 forecasts."""

import argparse
from pathlib import Path

from kurumi.m2_step4800 import MODEL_KEY, UPDATE
from score_m2_step2500_ashare import run as score_interim


def run(history, ledger, output, manifest_sha256):
    return score_interim(history, ledger, output, model_key=MODEL_KEY, update=UPDATE, manifest_sha256=manifest_sha256)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("history", "ledger", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args()
    run(args.history, args.ledger, args.output, args.manifest_sha256)
