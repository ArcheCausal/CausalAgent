"""真实 causal-learn MV-PC runner 的契约测试。"""

from __future__ import annotations

import numpy as np
import pandas as pd

from Agent.causal.causalachieve import run_mvpc_analysis
from Agent.deep_agent_tools.normalization import standardize_runner_graph


def _missing_csv() -> str:
    rng = np.random.default_rng(20261214)
    x = rng.normal(size=120)
    z = 0.8 * x + rng.normal(size=120)
    y = 1.2 * z + rng.normal(size=120)
    frame = pd.DataFrame({"x": x, "z": z, "y": y})
    frame.loc[::11, "x"] = np.nan
    frame.loc[1::13, "y"] = np.nan
    return frame.to_csv(index=False)


def test_mvpc_runner_preserves_missing_values_and_is_deterministic() -> None:
    csv_data = _missing_csv()
    kinds = {"x": "continuous", "z": "continuous", "y": "continuous"}
    first = run_mvpc_analysis(csv_data, semantic_kinds=kinds)
    second = run_mvpc_analysis(csv_data, semantic_kinds=kinds)

    assert first["success"] is True, first
    assert second["success"] is True, second
    assert first["algorithm"] == "mvpc"
    assert first["runner_version"] == "mvpc-runner-v1"
    assert first["raw_results"]["independence_test"] == "mv_fisherz"
    assert first["raw_results"]["correction_name"] == "MV_Crtn_Fisher_Z"
    assert first["diagnostics"]["missing_cell_count"] > 0
    assert first["diagnostics"]["random_seed_source"] == "frozen_csv_sha256"
    assert first["diagnostics"]["random_seed"] == second["diagnostics"]["random_seed"]
    assert first["raw_results"]["adjacency_matrix"] == second["raw_results"]["adjacency_matrix"]
    assert [node["id"] for node in first["data"]["nodes"]] == ["x", "z", "y"]
    graph = standardize_runner_graph(first, capability_id="causal.mvpc")
    assert graph.graph_semantics == "pdag"
    assert graph.nodes == ["x", "z", "y"]


def test_mvpc_runner_records_internal_seed_override_without_exposing_it_in_spec() -> None:
    csv_data = _missing_csv()
    result = run_mvpc_analysis(
        csv_data,
        semantic_kinds={"x": "continuous", "z": "continuous", "y": "continuous"},
        random_seed=17,
    )
    assert result["success"] is True, result
    assert result["diagnostics"]["random_seed"] == 17
    assert result["diagnostics"]["random_seed_source"] == "internal_override"


def test_mvpc_runner_rejects_complete_or_unconfirmed_inputs() -> None:
    complete = "x,z,y\n" + "".join(
        f"{index},{index + 1},{index + 2}\n" for index in range(20)
    )
    result = run_mvpc_analysis(
        complete,
        semantic_kinds={"x": "continuous", "z": "continuous", "y": "continuous"},
    )
    assert result["success"] is False
    assert result["error_type"] == "NotApplicable"

    unknown = run_mvpc_analysis(_missing_csv(), semantic_kinds={})
    assert unknown["success"] is False
    assert unknown["error_type"] == "NotApplicable"
