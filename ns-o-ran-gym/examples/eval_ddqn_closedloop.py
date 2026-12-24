#!/usr/bin/env python3
"""Closed-loop dynamic evaluation of trained RSLAQ DDQN checkpoints in ns-3.

Unlike the legacy static pipeline (extract_ddqn_weights.py + rescore_ddqn_standalone.py),
which collapsed the DDQN policy to a single fixed weight vector and forced intraAlgo=PF,
this script evaluates the trained DDQN checkpoint DYNAMICALLY in closed-loop IPC at every
control period (default: 10 ms) for the FULL ns-3 simulation window (e.g., 5.0 s).

At every step t, the agent applies the paper's P_STA decomposition:
    p_final(t) = static_fraction * p_static + (1 - static_fraction) * p_ddqn(s_t)
with defaults static_fraction=0.5 and p_static=[0.3333, 0.4000, 0.2667],
plus the DDQN-selected intra-slice scheduler (RR, PF, or BCQI) across all 198 actions.

When the simulation finishes naturally, ns-3 writes the true dynamic summary.csv,
slice_alloc.csv, timeseries.csv, and metadata.json. Both scoring scales are computed
and stored in separate clearly named columns (NEVER mixed):
  - score_v1: nsoran.scoring.score_summary_rows (MODA closed-loop scale)
  - score_v2: nsoran.scoring.score_summary_rows_v2 (Path C feasibility-first scale)
  - mean_paper_reward: RSLAQ paper Eq. 8/12 reward scale (diagnostic only)

Usage:
    python3 examples/eval_ddqn_closedloop.py \
        --ddqn-root results_controlled/heuristics_metaheuristics/20260811_rslaq_ddqn_paper/rslaq_ddqn_paper \
        --ns3-dir ../ns-3-dev \
        --output-root results_controlled/heuristics_metaheuristics/20260811_rslaq_ddqn_paper/rslaq_ddqn_paper/ddqn_dynamic_eval \
        --output-csv ddqn_scored_v2_dynamic_all.csv
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
GYM_DIR = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(GYM_DIR, "src"))
sys.path.insert(0, HERE)

import torch  # noqa: E402

from environments.rslaq_action_spaces import build_discrete_action_table  # noqa: E402
from environments.rslaq_env import RslaqEnv  # noqa: E402
from nsoran.scoring import (  # noqa: E402
    read_summary,
    score_summary_rows,
    score_summary_rows_v2,
)
from rslaq_train_ddqn import QNetwork, SCENARIO_UE_PROFILES  # noqa: E402

DIR_RE = re.compile(r"^ddqn_paper_(.*)_seed(\d+)$")
SCHED_ID_TO_COL = {0: "RR", 1: "PF", 2: "BCQI"}
_print_lock = threading.Lock()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


def parse_weights(weights_str: str) -> list[float]:
    vals = [float(x.strip()) for x in weights_str.split(",") if x.strip()]
    if len(vals) != 3:
        raise ValueError(f"Expected 3 weights, got {vals}")
    total = sum(vals)
    if total <= 0:
        raise ValueError(f"Weights must sum to > 0, got {vals}")
    return [v / total for v in vals]


def resolve_device(device_arg: str) -> torch.device:
    if device_arg == "auto":
        return torch.device("cuda" if torch.cuda.is_available() else "cpu")
    return torch.device(device_arg)


def load_qnetwork(ckpt_path: Path, state_shape: tuple[int, int], num_actions: int, device: torch.device) -> QNetwork:
    net = QNetwork(state_shape, num_actions).to(device)
    ckpt = torch.load(str(ckpt_path), map_location=device, weights_only=False)
    state = ckpt.get("online", ckpt)
    if isinstance(state, dict) and "online" in state:
        state = state["online"]
    net.load_state_dict(state)
    net.eval()
    return net


def greedy_act(net: QNetwork, state: np.ndarray, device: torch.device) -> int:
    with torch.no_grad():
        s = torch.FloatTensor(np.asarray(state)).unsqueeze(0).unsqueeze(0).to(device)
        q = net(s)
    return int(q.argmax(dim=1).item())


def compute_dynamic_summary_stats(
    prb_history: list[list[float]],
    sched_history: list[int],
    action_history: list[int],
) -> dict:
    """Summarize weights and scheduler distribution applied across a dynamic rollout."""
    if not prb_history:
        return {
            "w_embb": 0.0,
            "w_urllc": 0.0,
            "w_mtc": 0.0,
            "w_embb_std": 0.0,
            "w_urllc_std": 0.0,
            "w_mtc_std": 0.0,
            "sched_rr_pct": 0.0,
            "sched_pf_pct": 0.0,
            "sched_bcqi_pct": 0.0,
            "unique_actions": 0,
            "num_steps": 0,
        }
    arr = np.asarray(prb_history, dtype=np.float64)
    row_sums = arr.sum(axis=1, keepdims=True)
    weights_arr = np.divide(arr, np.where(row_sums > 0, row_sums, 1.0))
    mean_w = weights_arr.mean(axis=0)
    std_w = weights_arr.std(axis=0)
    n_steps = len(sched_history)
    sched_counts = {0: 0, 1: 0, 2: 0}
    for sid in sched_history:
        if sid in sched_counts:
            sched_counts[sid] += 1
    return {
        "w_embb": round(float(mean_w[0]), 6),
        "w_urllc": round(float(mean_w[1]), 6),
        "w_mtc": round(float(mean_w[2]), 6),
        "w_embb_std": round(float(std_w[0]), 6),
        "w_urllc_std": round(float(std_w[1]), 6),
        "w_mtc_std": round(float(std_w[2]), 6),
        "sched_rr_pct": round(100.0 * sched_counts[0] / n_steps, 2) if n_steps else 0.0,
        "sched_pf_pct": round(100.0 * sched_counts[1] / n_steps, 2) if n_steps else 0.0,
        "sched_bcqi_pct": round(100.0 * sched_counts[2] / n_steps, 2) if n_steps else 0.0,
        "unique_actions": len(set(action_history)),
        "num_steps": n_steps,
    }


def extract_kpi_fields(rows: list[dict]) -> dict:
    kpis = {r.get("slice", ""): r for r in rows}
    urllc = kpis.get("URLLC", {})
    return {
        "urllc_p99_ms": urllc.get("delay_ms_p99", ""),
        "urllc_pdr_pct": urllc.get("pdr_pct", ""),
        "min_sla_pct": round(
            min((float(r.get("sla_satisfaction_pct", 100.0)) for r in rows), default=0.0),
            4,
        ),
        "mean_sla_pct": round(
            (sum(float(r.get("sla_satisfaction_pct", 0.0)) for r in rows) / len(rows))
            if rows
            else 0.0,
            4,
        ),
    }


def build_cache_key(
    ckpt_path: Path,
    sim_time: float,
    app_start: float,
    drain_time: float,
    period_ms: int,
    p_sta_weights: list[float],
    p_sta_static_fraction: float,
    include_scheduler: bool,
) -> dict:
    return {
        "eval_mode": "dynamic_ipc",
        "checkpoint": str(ckpt_path.name),
        "checkpoint_mtime": round(ckpt_path.stat().st_mtime, 3),
        "sim_time": float(sim_time),
        "app_start": float(app_start),
        "drain_time": float(drain_time),
        "period_ms": int(period_ms),
        "p_sta_weights": [round(float(x), 6) for x in p_sta_weights],
        "p_sta_static_fraction": float(p_sta_static_fraction),
        "include_scheduler": bool(include_scheduler),
    }


def load_cached_sidecar(sidecar: Path, expected_key: dict) -> dict | None:
    if not sidecar.exists():
        return None
    try:
        data = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("failed") or data.get("status") != "ok":
        return None
    if data.get("cache_key") != expected_key:
        return None
    return data


def count_ipc_timeouts(sim_path: Path) -> int:
    count = 0
    for name in ("stderr", "stdout"):
        p = sim_path / name
        if p.exists():
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
                count += text.count("sem_timedwait timeout")
            except OSError:
                pass
    return count


def _copy_sim_artifacts(sim_path: Path, dest_dir: Path) -> Path | None:
    matches = list(sim_path.rglob("summary.csv"))
    if not matches:
        return None
    src_run_dir = matches[0].parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("summary.csv", "slice_alloc.csv", "timeseries.csv", "metadata.json"):
        src = src_run_dir / fname
        if src.exists():
            shutil.copy2(src, dest_dir / fname)
    for fname in ("stdout", "stderr", "rslaq-kpms.txt", "rslaq_actions_for_ns3.csv", "RslaqActions.txt"):
        src = sim_path / fname
        if src.exists():
            shutil.copy2(src, dest_dir.parent.parent.parent.parent / fname)
    return dest_dir / "summary.csv"


def eval_one(
    scenario: str,
    seed: int,
    ckpt_path: Path,
    ns3_dir: Path,
    output_root: Path,
    sim_time: float,
    app_start: float,
    drain_time: float,
    period_ms: int,
    ipc_timeout_ms: int,
    p_sta_weights: list[float],
    p_sta_static_fraction: float,
    include_scheduler: bool,
    device: torch.device,
) -> dict:
    run_root = output_root / f"scenario={scenario}" / f"seed={seed}"
    run_root.mkdir(parents=True, exist_ok=True)
    sidecar = run_root / "candidate.json"
    dest_run_dir = (
        run_root
        / "results_rslaq_network_only"
        / f"scenario={scenario}"
        / "mode=rslaq_ddqn_dynamic"
        / f"seed={seed}_run=1"
    )

    cache_key = build_cache_key(
        ckpt_path=ckpt_path,
        sim_time=sim_time,
        app_start=app_start,
        drain_time=drain_time,
        period_ms=period_ms,
        p_sta_weights=p_sta_weights,
        p_sta_static_fraction=p_sta_static_fraction,
        include_scheduler=include_scheduler,
    )
    cached = load_cached_sidecar(sidecar, cache_key)
    if cached is not None and (dest_run_dir / "summary.csv").exists():
        rec = dict(cached["record"])
        rec["source"] = "cache"
        log(
            f"[cache] {scenario} seed={seed} -> "
            f"v1={rec['score_v1']:.2f} v2={rec['score_v2']:.2f} "
            f"steps={rec['num_steps']} timeouts={rec['ipc_timeouts']}"
        )
        return rec

    t0 = time.monotonic()
    action_table = build_discrete_action_table(step=0.1, include_scheduler=include_scheduler)
    num_actions = len(action_table)
    ue_profile = SCENARIO_UE_PROFILES.get(scenario, SCENARIO_UE_PROFILES["normal"])

    scenario_configuration = {
        "scenario": [scenario],
        "seed": [seed],
        "seed_cycle": [999999],
        "simTime": [sim_time],
        "appStart": [app_start],
        "drainTimeSec": [drain_time],
        "periodMs": [period_ms],
        "txPower": [43],
        "tddPattern": ["D|D|8D|4GB|4U|U|U"],
        "rlcMode": ["um"],
        "ipcTimeoutMs": [ipc_timeout_ms],
        "baselineMode": ["slice_weighted_pf"],
        "embbUes": [int(ue_profile[0])],
        "urllcUes": [int(ue_profile[1])],
        "mtcUes": [int(ue_profile[2])],
    }
    sla_config = {
        "reward_mode": "paper",
        "alpha": p_sta_weights[0],
        "beta": p_sta_weights[1],
        "gamma": p_sta_weights[2],
        "terminate_on_sla_violation": False,
    }

    ipc_tmp = run_root / "_ipc_run"
    if ipc_tmp.exists():
        shutil.rmtree(ipc_tmp, ignore_errors=True)
    ipc_tmp.mkdir(parents=True, exist_ok=True)

    env = RslaqEnv(
        ns3_path=str(ns3_dir),
        scenario_configuration=scenario_configuration,
        output_folder=str(ipc_tmp),
        optimized=False,
        action_mode="discrete",
        observation_mode="paper",
        max_steps=10000,
        apply_p_sta=True,
        p_sta_weights=p_sta_weights,
        p_sta_static_fraction=p_sta_static_fraction,
        include_scheduler=include_scheduler,
        sla_config=sla_config,
        enable_step_logging=False,
    )
    # Surface timeout warnings from RslaqSim so we can accurately audit ipc_timeouts.
    env.environment["NS_LOG"] = "RslaqSim=level_warn"

    net = load_qnetwork(ckpt_path, (4, 4), num_actions, device)
    prb_history: list[list[float]] = []
    sched_history: list[int] = []
    action_history: list[int] = []
    ep_reward = 0.0
    ipc_timeouts = 0
    exit_code = None
    sim_path: Path | None = None

    log(
        f"[run  ] {scenario} seed={seed} appStart={app_start} simTime={sim_time} "
        f"p_sta={p_sta_static_fraction} ckpt={ckpt_path.name}"
    )

    try:
        obs, _ = env.reset()
        sim_path = Path(env.sim_path)
        state = obs.copy()

        while not env.is_simulation_over():
            a = greedy_act(net, state, device)
            next_obs, reward, _terminated, _truncated, info = env.step(a)
            ep_reward += float(reward)
            ai = info.get("action_info", {})
            prb = ai.get("prb_pct")
            if prb is not None:
                prb_history.append([float(x) for x in prb])
                sched_history.append(int(ai.get("scheduler_id", -1)))
                action_history.append(int(a))
            state = next_obs.copy()
            if env.is_simulation_over():
                break

        # Ensure rslaq-sim finishes WriteSummaryCsv before tearing down IPC.
        if env.sim_process is not None and env.sim_process.poll() is None:
            wait_deadline = time.monotonic() + 60.0
            while env.sim_process.poll() is None and time.monotonic() < wait_deadline:
                try:
                    if env.controlSemaphore is not None:
                        env.controlSemaphore.release()
                except Exception:
                    pass
                try:
                    env.sim_process.wait(timeout=0.5)
                except Exception:
                    pass
            env.read_streams()

        if env.sim_process is not None:
            exit_code = env.sim_process.returncode

        ipc_timeouts = count_ipc_timeouts(sim_path)
        summary_csv = _copy_sim_artifacts(sim_path, dest_run_dir)
    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 2)
        payload = {
            "status": "error",
            "failed": True,
            "reason": str(exc),
            "cache_key": cache_key,
            "elapsed_s": elapsed,
        }
        sidecar.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        log(f"[FAIL ] {scenario} seed={seed}: {exc}")
        return {
            "scenario": scenario,
            "seed": seed,
            "method": "rslaq_ddqn",
            "status": "error",
            "reason": str(exc),
            "elapsed_s": elapsed,
        }
    finally:
        try:
            env.close()
        except Exception:
            pass
        # Clean bulky IPC scratch folder after artifacts are copied.
        if ipc_tmp.exists():
            shutil.rmtree(ipc_tmp, ignore_errors=True)

    elapsed = round(time.monotonic() - t0, 2)
    if summary_csv is None or not summary_csv.exists():
        payload = {
            "status": "no_summary",
            "failed": True,
            "exit_code": exit_code,
            "ipc_timeouts": ipc_timeouts,
            "cache_key": cache_key,
            "elapsed_s": elapsed,
        }
        sidecar.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        log(f"[FAIL ] {scenario} seed={seed}: summary.csv missing (exit={exit_code})")
        return {
            "scenario": scenario,
            "seed": seed,
            "method": "rslaq_ddqn",
            "status": "no_summary",
            "exit_code": exit_code,
            "ipc_timeouts": ipc_timeouts,
            "elapsed_s": elapsed,
        }

    rows = read_summary(summary_csv)
    if not rows:
        payload = {
            "status": "empty_summary",
            "failed": True,
            "exit_code": exit_code,
            "ipc_timeouts": ipc_timeouts,
            "cache_key": cache_key,
            "elapsed_s": elapsed,
        }
        sidecar.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        log(f"[FAIL ] {scenario} seed={seed}: empty summary.csv")
        return {
            "scenario": scenario,
            "seed": seed,
            "method": "rslaq_ddqn",
            "status": "empty_summary",
            "elapsed_s": elapsed,
        }

    score_v1 = score_summary_rows(rows)
    score_v2 = score_summary_rows_v2(rows)
    dyn_stats = compute_dynamic_summary_stats(prb_history, sched_history, action_history)
    kpi_fields = extract_kpi_fields(rows)

    rec = {
        "scenario": scenario,
        "seed": seed,
        "method": "rslaq_ddqn",
        "eval_mode": "dynamic_ipc",
        "score_v2": round(float(score_v2), 6),
        "score_v1": round(float(score_v1), 6),
        "mean_paper_reward": round(float(ep_reward), 6),
        **dyn_stats,
        **kpi_fields,
        "ipc_timeouts": ipc_timeouts,
        "exit_code": exit_code,
        "elapsed_s": elapsed,
        "source": "ns3_ipc",
        "status": "ok",
    }
    payload = {
        "status": "ok",
        "failed": False,
        "eval_mode": "dynamic_ipc",
        "cache_key": cache_key,
        "record": rec,
    }
    sidecar.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    log(
        f"[done ] {scenario} seed={seed} -> v1={score_v1:.2f} v2={score_v2:.2f} "
        f"w=[{dyn_stats['w_embb']:.3f},{dyn_stats['w_urllc']:.3f},{dyn_stats['w_mtc']:.3f}] "
        f"sched(RR/PF/BCQI)={dyn_stats['sched_rr_pct']:.0f}/{dyn_stats['sched_pf_pct']:.0f}/{dyn_stats['sched_bcqi_pct']:.0f}% "
        f"steps={dyn_stats['num_steps']} uniq={dyn_stats['unique_actions']} "
        f"timeouts={ipc_timeouts} ({elapsed:.1f}s)"
    )
    return rec


FIELDNAMES = [
    "scenario",
    "seed",
    "method",
    "eval_mode",
    "score_v2",
    "score_v1",
    "mean_paper_reward",
    "w_embb",
    "w_urllc",
    "w_mtc",
    "w_embb_std",
    "w_urllc_std",
    "w_mtc_std",
    "sched_rr_pct",
    "sched_pf_pct",
    "sched_bcqi_pct",
    "unique_actions",
    "num_steps",
    "urllc_p99_ms",
    "urllc_pdr_pct",
    "min_sla_pct",
    "mean_sla_pct",
    "ipc_timeouts",
    "exit_code",
    "elapsed_s",
    "source",
    "status",
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ddqn-root", required=True, help="Dir containing ddqn_paper_<sc>_seed<N>/")
    ap.add_argument("--ns3-dir", default=os.path.join(GYM_DIR, "..", "ns-3-dev"))
    ap.add_argument("--output-root", required=True)
    ap.add_argument("--output-csv", required=True)
    ap.add_argument("--scenarios", default="", help="Comma-separated scenario filter")
    ap.add_argument("--seeds", default="", help="Comma-separated seed filter")
    ap.add_argument("--sim-time", type=float, default=5.0)
    ap.add_argument("--app-start", type=float, default=0.5)
    ap.add_argument("--drain-time", type=float, default=0.2)
    ap.add_argument("--period-ms", type=int, default=10)
    ap.add_argument("--ipc-timeout-ms", type=int, default=2000)
    ap.add_argument("--p-sta-weights", default="0.3333,0.4000,0.2667")
    ap.add_argument("--p-sta-static-fraction", type=float, default=0.5)
    ap.set_defaults(include_scheduler=True)
    ap.add_argument("--no-include-scheduler", action="store_false", dest="include_scheduler")
    ap.add_argument("--checkpoint", choices=["best", "final"], default="best")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--device", choices=["auto", "cpu", "cuda"], default="cpu")
    args = ap.parse_args()

    jobs = max(1, min(int(args.jobs), 8))
    p_sta_weights = parse_weights(args.p_sta_weights)
    ddqn_root = Path(args.ddqn_root).resolve()
    ns3_dir = Path(args.ns3_dir).resolve()
    output_root = Path(args.output_root).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    device = resolve_device(args.device)

    wanted_scenarios = {s.strip() for s in args.scenarios.split(",") if s.strip()} if args.scenarios else None
    wanted_seeds = {int(s.strip()) for s in args.seeds.split(",") if s.strip()} if args.seeds else None

    tasks: list[tuple[str, int, Path]] = []
    if not ddqn_root.exists():
        print(f"[ERROR] ddqn-root not found: {ddqn_root}", file=sys.stderr)
        return 1

    for entry in sorted(ddqn_root.iterdir()):
        if not entry.is_dir():
            continue
        m = DIR_RE.match(entry.name)
        if not m:
            continue
        scenario, seed = m.group(1), int(m.group(2))
        if wanted_scenarios is not None and scenario not in wanted_scenarios:
            continue
        if wanted_seeds is not None and seed not in wanted_seeds:
            continue
        ckpt_path = entry / f"ddqn_{args.checkpoint}.pt"
        if not ckpt_path.exists():
            log(f"[SKIP] missing checkpoint: {ckpt_path}")
            continue
        tasks.append((scenario, seed, ckpt_path))

    if not tasks:
        print(f"[WARN] No matching DDQN checkpoints in {ddqn_root}", file=sys.stderr)
        return 1

    log(f"Dynamic closed-loop DDQN evaluation: {len(tasks)} runs, jobs={jobs}, device={device}, appStart={args.app_start}, simTime={args.sim_time}")
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futs = [
            pool.submit(
                eval_one,
                scenario,
                seed,
                ckpt_path,
                ns3_dir,
                output_root,
                args.sim_time,
                args.app_start,
                args.drain_time,
                args.period_ms,
                args.ipc_timeout_ms,
                p_sta_weights,
                args.p_sta_static_fraction,
                args.include_scheduler,
                device,
            )
            for scenario, seed, ckpt_path in tasks
        ]
        for fut in as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: (r.get("scenario", ""), int(r.get("seed", 0))))
    out_csv = Path(args.output_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES, extrasaction="ignore")
        w.writeheader()
        for r in results:
            w.writerow({k: r.get(k, "") for k in FIELDNAMES})

    ok = sum(1 for r in results if r.get("status") == "ok")
    total_to = sum(int(r.get("ipc_timeouts", 0) or 0) for r in results)
    log(f"\n[OK] {ok}/{len(results)} dynamic evals -> {out_csv} (total ipc_timeouts={total_to})")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
