"""Fixed causal runner registry; no runtime import paths or dynamic tool list."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from Agent.deep_agent_tools.algorithm_specs import (
    DEFAULT_ALGORITHM_SPECS,
    AlgorithmSpec,
)
from Agent.deep_agent_tools.error_codes import SafeErrorCode


Runner = Callable[[str, Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]


class RunnerRegistryError(ValueError):
    def __init__(self, code: SafeErrorCode) -> None:
        super().__init__(code.value)
        self.safe_error_code = code


@dataclass(frozen=True)
class RunnerSpec:
    capability_id: str
    version: str
    spec_digest: str
    timeout_seconds: int
    concurrency: int
    runner: Runner


def _pc(
    csv_data: str, parameters: Mapping[str, Any], artifacts: Mapping[str, Any]
) -> dict[str, Any]:
    from Agent.causal.causalachieve import run_pc_analysis

    return run_pc_analysis(
        csv_data,
        alpha=float(parameters.get("alpha", 0.05)),
        test=str(parameters.get("test") or "auto"),
        semantic_kinds=artifacts.get("semantic_kinds"),
    )


def _mvpc(
    csv_data: str, parameters: Mapping[str, Any], artifacts: Mapping[str, Any]
) -> dict[str, Any]:
    from Agent.causal.causalachieve import run_mvpc_analysis

    return run_mvpc_analysis(
        csv_data,
        alpha=float(parameters.get("alpha", 0.05)),
        semantic_kinds=artifacts.get("semantic_kinds"),
    )


def _olc(
    csv_data: str, parameters: Mapping[str, Any], _artifacts: Mapping[str, Any]
) -> dict[str, Any]:
    from Agent.causal.causalachieve import run_olc_analysis

    return run_olc_analysis(
        csv_data,
        alpha=float(parameters.get("alpha", 0.05)),
        beta=float(parameters.get("beta", 0.01)),
    )

def _direct_lingam(
    csv_data: str, _parameters: Mapping[str, Any], _artifacts: Mapping[str, Any]
) -> dict[str, Any]:
    from Agent.causal.causalachieve import run_direct_lingam_analysis

    return run_direct_lingam_analysis(csv_data)


def _cdfm(
    csv_data: str, parameters: Mapping[str, Any], _artifacts: Mapping[str, Any]
) -> dict[str, Any]:
    from Agent.causal.cdfm_runner import run_cdfm_analysis

    return run_cdfm_analysis(csv_data, threshold=parameters.get("threshold"))


def _pcmci_plus(
    csv_data: str, parameters: Mapping[str, Any], artifacts: Mapping[str, Any],
) -> dict[str, Any]:
    from .pcmci_plus import run_pcmci_plus

    return run_pcmci_plus(csv_data, parameters, artifacts)


BACKDOOR_OLS_RUNNER_VERSION = "backdoor-ols-runner-v4"


def _backdoor_ols(
    csv_data: str,
    parameters: Mapping[str, Any],
    artifacts: Mapping[str, Any],
) -> dict[str, Any]:
    import io

    import pandas as pd

    from Agent.CausalAgentMCP.inference.ate import AteNotApplicable, estimate_ate
    from Agent.deep_agent_tools.ate_applicability import ATE_REASON_SUMMARIES
    from Agent.deep_agent_tools.models import StandardizedGraph
    from Agent.CausalAgentMCP.inference.interventions import InterventionNotApplicable

    graph = StandardizedGraph.model_validate(artifacts["standardized_graph"])
    frame = pd.read_csv(io.StringIO(csv_data))
    try:
        effect = estimate_ate(
            graph=graph,
            data=frame,
            treatment=str(parameters["treatment"]),
            outcome=str(parameters["outcome"]),
            effect_request=parameters["effect_request"],
            execution_context=artifacts.get("effect_execution_context"),
            semantic_kinds=artifacts.get("semantic_kinds"),
        )
    except InterventionNotApplicable as exc:
        return {
            "schema_version": "causal_estimation_v2", "success": False,
            "algorithm": "backdoor_ols", "runner_version": BACKDOOR_OLS_RUNNER_VERSION,
            "error_type": "NotApplicable", "reason_code": exc.reason_code,
            "support": exc.support, "effect_request": parameters["effect_request"],
        }
    except AteNotApplicable as exc:
        return {
            "schema_version": "causal_estimation_v2",
            "success": False,
            "algorithm": "backdoor_ols",
            "runner_version": BACKDOOR_OLS_RUNNER_VERSION,
            "error_type": "NotApplicable",
            "reason_code": (
                exc.reason_code if exc.reason_code in ATE_REASON_SUMMARIES else None
            ),
        }
    return {
        "schema_version": "causal_estimation_v2",
        "success": True,
        "algorithm": "backdoor_ols",
        "runner_version": BACKDOOR_OLS_RUNNER_VERSION,
        "causal_effect": effect,
    }


G_FORMULA_RUNNER_VERSION = "g-formula-runner-v3"


def _g_formula(
    csv_data: str,
    parameters: Mapping[str, Any],
    artifacts: Mapping[str, Any],
) -> dict[str, Any]:
    import io

    import pandas as pd

    from Agent.CausalAgentMCP.inference.g_formula import (
        GFormulaNotApplicable,
        estimate_g_formula,
    )
    from Agent.deep_agent_tools.models import StandardizedGraph
    from Agent.CausalAgentMCP.inference.interventions import InterventionNotApplicable

    graph = StandardizedGraph.model_validate(artifacts["standardized_graph"])
    frame = pd.read_csv(io.StringIO(csv_data))
    try:
        effect = estimate_g_formula(
            graph=graph,
            data=frame,
            treatment=str(parameters["treatment"]),
            outcome=str(parameters["outcome"]),
            effect_request=parameters["effect_request"],
            execution_context=artifacts.get("effect_execution_context"),
            semantic_kinds=artifacts.get("semantic_kinds"),
            outcome_model=str(parameters.get("outcome_model") or "linear"),
            bootstrap=int(parameters.get("bootstrap", 200)),
        )
    except InterventionNotApplicable as exc:
        return {
            "schema_version": "causal_estimation_v2", "success": False,
            "algorithm": "g_formula", "runner_version": G_FORMULA_RUNNER_VERSION,
            "error_type": "NotApplicable", "reason_code": exc.reason_code,
            "support": exc.support, "effect_request": parameters["effect_request"],
        }
    except GFormulaNotApplicable as exc:
        return {
            "schema_version": "causal_estimation_v2",
            "success": False,
            "algorithm": "g_formula",
            "runner_version": G_FORMULA_RUNNER_VERSION,
            "error_type": "NotApplicable",
            "message": str(exc),
        }
    return {
        "schema_version": "causal_estimation_v2",
        "success": True,
        "algorithm": "g_formula",
        "runner_version": G_FORMULA_RUNNER_VERSION,
        "causal_effect": effect,
    }


class RunnerRegistry:
    """Index the enabled reviewed capabilities and reject incompatible callers."""

    def __init__(self, entries: list[RunnerSpec]) -> None:
        by_capability: dict[str, RunnerSpec] = {}
        for entry in entries:
            if entry.capability_id in by_capability:
                raise ValueError("duplicate MCP capability")
            by_capability[entry.capability_id] = entry
        self._entries = dict(by_capability)

    def resolve(self, capability_id: str, version: str, spec_digest: str) -> RunnerSpec:
        entry = self._entries.get(capability_id)
        if entry is None:
            raise RunnerRegistryError(SafeErrorCode.UNKNOWN_CAPABILITY)
        if entry.version != version or entry.spec_digest != spec_digest:
            raise RunnerRegistryError(
                SafeErrorCode.MCP_CAPABILITY_VERSION_UNSUPPORTED
            )
        return entry

    def capability_summary(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            (entry.capability_id, entry.version, entry.spec_digest)
            for entry in sorted(self._entries.values(), key=lambda item: item.capability_id)
        )


def build_default_registry() -> RunnerRegistry:
    runners = {
        "causal.pc": _pc,
        "causal.mvpc": _mvpc,
        "causal.olc": _olc,
        "causal.direct_lingam": _direct_lingam,
        "causal.cdfm": _cdfm,
        "causal.pcmci_plus": _pcmci_plus,
        "causal.backdoor_ols": _backdoor_ols,
        "causal.g_formula": _g_formula,
    }
    entries = [
        (spec, runners[spec.capability_id]) for spec in DEFAULT_ALGORITHM_SPECS
    ]
    return RunnerRegistry(
        [
            RunnerSpec(
                capability_id=spec.capability_id,
                version=spec.version,
                spec_digest=spec.spec_digest,
                timeout_seconds=spec.default_timeout_seconds,
                concurrency=spec.default_concurrency,
                runner=runner,
            )
            for spec, runner in entries
        ]
    )
