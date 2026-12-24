import sys
from pathlib import Path
import numpy as np
import pytest

GYM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(GYM_DIR / "src"))
sys.path.insert(0, str(GYM_DIR / "examples"))

from environments.rslaq_action_spaces import (  # noqa: E402
    build_discrete_action_table,
    discrete_action_to_prb,
    DEFAULT_WEIGHTS,
)
import eval_ddqn_closedloop as edc  # noqa: E402
import extract_ddqn_weights as exw  # noqa: E402


def test_p_sta_50_50_decomposition_discrete():
    table = build_discrete_action_table(step=0.1, include_scheduler=True)
    assert len(table) == 198

    # Pick an extreme action (1.0, 0.0, 0.0, sch=0 RR)
    idx = next(i for i, a in enumerate(table) if a == (1.0, 0.0, 0.0, 0))
    prb_pct, sch_id = discrete_action_to_prb(
        idx, table, weights=DEFAULT_WEIGHTS, static_fraction=0.5, apply_p_sta=True
    )
    expected = (0.5 * DEFAULT_WEIGHTS / DEFAULT_WEIGHTS.sum() + 0.5 * np.array([1.0, 0.0, 0.0])) * 100.0
    assert sch_id == 0
    assert np.allclose(prb_pct, expected, atol=1e-4)
    assert np.isclose(prb_pct.sum(), 100.0, atol=1e-6)


def test_compute_dynamic_summary_stats_tracks_variation():
    prb_history = [
        [66.665, 20.0, 13.335],
        [16.665, 70.0, 13.335],
        [16.665, 20.0, 63.335],
        [66.665, 20.0, 13.335],
    ]
    sched_history = [0, 1, 2, 1]
    action_history = [10, 20, 30, 10]
    stats = edc.compute_dynamic_summary_stats(prb_history, sched_history, action_history)
    assert stats["num_steps"] == 4
    assert stats["unique_actions"] == 3
    assert stats["sched_rr_pct"] == 25.0
    assert stats["sched_pf_pct"] == 50.0
    assert stats["sched_bcqi_pct"] == 25.0
    assert stats["w_embb_std"] > 0.1
    assert np.isclose(stats["w_embb"] + stats["w_urllc"] + stats["w_mtc"], 1.0, atol=1e-5)


def test_extract_ddqn_weights_averages_all_steps_not_last_only(monkeypatch):
    class FakeEnv:
        def __init__(self):
            self.step_idx = 0
            self._prbs = [
                [60.0, 20.0, 20.0],
                [20.0, 60.0, 20.0],
                [40.0, 40.0, 20.0],
            ]

        def reset(self):
            self.step_idx = 0
            return np.zeros((4, 4), dtype=np.float32), {}

        def step(self, action):
            prb = self._prbs[self.step_idx]
            self.step_idx += 1
            done = self.step_idx >= len(self._prbs)
            return np.zeros((4, 4), dtype=np.float32), 1.0, done, False, {"action_info": {"prb_pct": prb}}

    monkeypatch.setattr(exw, "greedy_act", lambda net, state: 0)
    mean_prb, mean_reward, steps = exw.evaluate_run(None, FakeEnv(), 198, episodes=1, ntsr=10)
    assert steps == 3
    assert np.isclose(mean_reward, 3.0)
    assert np.allclose(mean_prb, [40.0, 40.0, 20.0], atol=1e-6)
    # Must NOT equal last step only if we change last step:
    class FakeEnv2(FakeEnv):
        def __init__(self):
            super().__init__()
            self._prbs = [
                [80.0, 10.0, 10.0],
                [20.0, 70.0, 10.0],
                [20.0, 10.0, 70.0],
            ]
    mean_prb2, _, _ = exw.evaluate_run(None, FakeEnv2(), 198, episodes=1, ntsr=10)
    assert np.allclose(mean_prb2, [40.0, 30.0, 30.0], atol=1e-6)
    assert not np.allclose(mean_prb2, [20.0, 10.0, 70.0])


def test_consolidate_ddqn_moda_is_idempotent_and_separates_static_label(tmp_path):
    import pandas as pd
    import consolidate_ddqn_moda as cdm

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    base = pd.DataFrame(
        [
            {
                "scenario": "low_traffic",
                "method": "RSLAQ fixed [0.33,0.40,0.27]",
                "seed": 1,
                "w_embb": 0.3333,
                "w_urllc": 0.4,
                "w_mtc": 0.2667,
                "score": 80.0,
                "source": "cache",
            },
            {
                "scenario": "low_traffic",
                "method": "MODA-Q",
                "seed": 1,
                "w_embb": 0.5,
                "w_urllc": 0.1,
                "w_mtc": 0.4,
                "score": 85.0,
                "source": "cache",
            },
        ]
    )
    base.to_csv(models_dir / "evaluation_closedloop.csv", index=False)

    ddqn_csv = tmp_path / "ddqn_moda_dynamic.csv"
    pd.DataFrame(
        [
            {
                "scenario": "low_traffic",
                "seed": 1,
                "w_embb": 0.45,
                "w_urllc": 0.25,
                "w_mtc": 0.30,
                "score_v1": 92.5,
                "score_v2": 99.0,
                "status": "ok",
            },
            {
                "scenario": "low_traffic",
                "seed": 2,
                "w_embb": 0.0,
                "w_urllc": 0.0,
                "w_mtc": 0.0,
                "score_v1": "",
                "score_v2": "",
                "status": "error",
            },
        ]
    ).to_csv(ddqn_csv, index=False)

    # First run
    merged1, agg1 = cdm.consolidate_moda_csvs(models_dir, ddqn_csv)
    assert set(merged1["method"]) == {
        "P_STA default [0.33,0.40,0.27]",
        "MODA-Q",
        "RSLAQ DDQN",
    }
    assert len(merged1) == 3
    ddqn_row = merged1[merged1["method"] == "RSLAQ DDQN"].iloc[0]
    assert np.isclose(ddqn_row["score"], 92.5)  # uses score_v1, NOT score_v2
    assert ddqn_row["source"] == "ns3_ipc_dynamic"
    assert len(agg1) == 3

    # Second run must be completely idempotent
    merged2, agg2 = cdm.consolidate_moda_csvs(models_dir, ddqn_csv)
    assert len(merged2) == 3
    assert set(merged2["method"]) == set(merged1["method"])
    assert np.allclose(merged2["score"].values, merged1["score"].values)

