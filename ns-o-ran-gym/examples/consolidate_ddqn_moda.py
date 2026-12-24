#!/usr/bin/env python3
"""Consolidate dynamic RSLAQ DDQN closed-loop results into the MODA tables and figures.

Idempotently updates models/evaluation_closedloop.csv and
models/evaluation_closedloop_aggregate.csv by:
  1. Preserving all existing cached MODA-Q/BC/RWR, Best meta, and Equal rows.
  2. Relabeling the static baseline "RSLAQ fixed [0.33,0.40,0.27]" as
     "P_STA default [0.33,0.40,0.27]" (so it is never confused with dynamic DDQN).
  3. Replacing any prior "RSLAQ DDQN" rows with the real dynamic closed-loop
     results from eval_ddqn_closedloop.py (score_v1, 50% static + 50% DDQN via IPC).
  4. Optionally running analyze_closedloop_radio_efficiency.py and
     generate_moda_paper_artifacts.py to refresh efficiency CSVs and IEEE figures.

Usage:
    python3 examples/consolidate_ddqn_moda.py --ddqn-csv ../models/ddqn_moda_dynamic.csv
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pandas as pd

EXAMPLES_DIR = Path(__file__).resolve().parent
REPO_ROOT = EXAMPLES_DIR.parents[1]
DEFAULT_MODELS_DIR = REPO_ROOT / "models"

STATIC_OLD_LABEL = "RSLAQ fixed [0.33,0.40,0.27]"
STATIC_NEW_LABEL = "P_STA default [0.33,0.40,0.27]"
DDQN_DYNAMIC_LABEL = "RSLAQ DDQN"


def consolidate_moda_csvs(
    models_dir: Path,
    ddqn_csv: Path,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Merge dynamic RSLAQ DDQN (score_v1) into MODA evaluation CSVs idempotently."""
    eval_csv = models_dir / "evaluation_closedloop.csv"
    agg_csv = models_dir / "evaluation_closedloop_aggregate.csv"

    base_df = pd.read_csv(eval_csv)
    ddqn_df = pd.read_csv(ddqn_csv)

    # 1. Relabel the static vector honestly as P_STA default (idempotent).
    base_df["method"] = base_df["method"].replace({STATIC_OLD_LABEL: STATIC_NEW_LABEL})

    # 2. Remove any previous dynamic RSLAQ DDQN rows before appending fresh ones.
    base_df = base_df[base_df["method"] != DDQN_DYNAMIC_LABEL].copy()

    ok_df = ddqn_df[ddqn_df["status"] == "ok"].copy()
    if ok_df.empty:
        raise ValueError(f"No rows with status=='ok' found in {ddqn_csv}")

    ddqn_rows = pd.DataFrame(
        {
            "scenario": ok_df["scenario"].astype(str),
            "method": DDQN_DYNAMIC_LABEL,
            "seed": ok_df["seed"].astype(int),
            "w_embb": ok_df["w_embb"].astype(float),
            "w_urllc": ok_df["w_urllc"].astype(float),
            "w_mtc": ok_df["w_mtc"].astype(float),
            "score": ok_df["score_v1"].astype(float),
            "source": "ns3_ipc_dynamic",
        }
    )

    merged = (
        pd.concat([base_df, ddqn_rows], ignore_index=True)
        .sort_values(["scenario", "method", "seed"])
        .reset_index(drop=True)
    )
    agg = (
        merged.groupby(["scenario", "method"])["score"]
        .agg(["mean", "std", "min", "max", "count"])
        .reset_index()
    )

    merged.to_csv(eval_csv, index=False)
    agg.to_csv(agg_csv, index=False)
    return merged, agg


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--models-dir", type=Path, default=DEFAULT_MODELS_DIR)
    ap.add_argument("--ddqn-csv", type=Path, required=True)
    ap.add_argument("--skip-artifacts", action="store_true")
    args = ap.parse_args()

    models_dir = args.models_dir.resolve()
    ddqn_csv = args.ddqn_csv.resolve()
    merged, agg = consolidate_moda_csvs(models_dir, ddqn_csv)

    print(f"[OK] Updated {models_dir / 'evaluation_closedloop.csv'} ({len(merged)} rows)")
    print(f"[OK] Updated {models_dir / 'evaluation_closedloop_aggregate.csv'} ({len(agg)} rows)")

    if not args.skip_artifacts:
        for script in (
            EXAMPLES_DIR / "analyze_closedloop_radio_efficiency.py",
            EXAMPLES_DIR / "generate_moda_paper_artifacts.py",
        ):
            print(f"[RUN] {script.name}")
            res = subprocess.run([sys.executable, str(script)], check=False)
            if res.returncode != 0:
                print(f"[WARN] {script.name} exited with code {res.returncode}", file=sys.stderr)
                return res.returncode

    return 0


if __name__ == "__main__":
    sys.exit(main())
