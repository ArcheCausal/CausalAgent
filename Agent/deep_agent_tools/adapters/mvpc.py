"""MV-PC 的输入准入与执行适配。"""

from __future__ import annotations

from Agent.deep_agent_tools.algorithm_specs import MVPC_SPEC
from Agent.deep_agent_tools.error_codes import SafeErrorCode
from Agent.deep_agent_tools.models import DataProfile

from .base import AdapterInput, BaseAlgorithmAdapter


class MvpcAdapter(BaseAlgorithmAdapter):
    def __init__(self, *, executor, raw_backend=None) -> None:
        super().__init__(spec=MVPC_SPEC, executor=executor, raw_backend=raw_backend)

    def validate_input(self, adapter_input: AdapterInput):
        profile: DataProfile = adapter_input.data_profile
        if profile.row_count <= 0 or profile.column_count < 2:
            return "invalid_input", SafeErrorCode.ALGORITHM_INPUT_INVALID
        if profile.empty_columns or profile.constant_columns:
            return "not_applicable", SafeErrorCode.ALGORITHM_NOT_APPLICABLE
        if profile.non_finite_columns:
            return "invalid_input", SafeErrorCode.ALGORITHM_INPUT_INVALID
        if not profile.missing_columns:
            return "not_applicable", SafeErrorCode.ALGORITHM_NOT_APPLICABLE
        if profile.categorical_columns:
            return "not_applicable", SafeErrorCode.ALGORITHM_NOT_APPLICABLE
        if set(profile.numeric_columns) != set(profile.column_names):
            return "not_applicable", SafeErrorCode.ALGORITHM_NOT_APPLICABLE
        if any(
            (adapter_input.semantic_kinds or {}).get(column) != "continuous"
            for column in profile.column_names
        ):
            return "not_applicable", SafeErrorCode.ALGORITHM_NOT_APPLICABLE
        return None


__all__ = ["MvpcAdapter"]
