"""Validate retained observations from partially successful prediction batches.

Usable here means retainable observations, not eligibility for a ranking or a
scientific claim. Consumers must still apply their candidate-level requirements.
No quality flag can substitute for validation of the rows themselves.
"""
from html import escape

from src.system.scientific_contracts import AgentErrorCode, ObservationStatus, ToolProvenance, ToolResult


_ROW_FAILURES = {'failed': '计算失败', 'invalid_input': '输入无效', 'unavailable': '工具不可用',
                 'not_calculated': '未返回计算结果'}


def molecular_batch_coverage(expected, rows, *, identities=None, allow_reordered=False):
    """Match each checked row to its input position; reject foreign or ambiguous identities."""
    reported = identities if identities is not None else [row['smiles'] for row in rows]
    states = [row.get('status', 'succeeded') for row in rows]
    if not reported or any(state != 'succeeded' and state not in _ROW_FAILURES for state in states):
        return None
    if reported != expected:
        seen = set(reported)
        if (len(set(expected)) != len(expected) or len(seen) != len(reported) or not seen.issubset(expected)
                or not allow_reordered and reported != [s for s in expected if s in seen]):
            return None
        by_smiles = dict(zip(reported, states))
        states = [by_smiles.get(s, 'not_calculated') for s in expected]
    return [dict(position=i, smiles=s, status=status) for i, (s, status) in enumerate(zip(expected, states), 1)]


def batch_failure_message(coverage):
    return '；'.join(f"第 {row['position']} 项 {row['smiles']} {_ROW_FAILURES[row['status']]}"
                    for row in coverage if row['status'] != 'succeeded') + '。'


def validate_molecular_batch_coverage(item, canonical_input, *, allow_reordered=False):
    """Check typed rows and finalize the observation before any ledger or status write."""
    from dataclasses import replace
    from rdkit import Chem
    from src.agent.evidence import EvidenceLedger

    rejected = ToolResult.error_result(item.tool_name, AgentErrorCode.INVALID_OUTPUT,
        '返回的分子与输入清单无法对应，本项结果未采用。')
    if not isinstance(item.data, list) or not item.data:
        return rejected
    params = Chem.SmilesParserParams()
    params.parseName = False
    params.allowCXSMILES = False
    identities = []
    for row in item.data:
        value = row.get('smiles') if isinstance(row, dict) else None
        mol = Chem.MolFromSmiles(value, params) if isinstance(value, str) else None
        if mol is None:
            return rejected
        identities.append(Chem.MolToSmiles(mol))
    coverage = molecular_batch_coverage(canonical_input.splitlines(), item.data,
                                        identities=identities, allow_reordered=allow_reordered)
    if coverage is None:
        return rejected
    if all(row['status'] == 'succeeded' for row in coverage):
        return item
    if (item.tool_name not in {'property_calculator', 'drug_likeness_assessment'}
            or item.quality.get('validated') is not True or item.error is not None
            or item.provenance.demo_mode or item.provenance.fallback_used
            or item.provenance.output_digest not in (None, EvidenceLedger.output_digest(item.data))):
        return rejected
    message = batch_failure_message(coverage)
    retained = [row for row in item.data if row.get('status', 'succeeded') == 'succeeded']
    if not retained:
        return ToolResult.error_result(item.tool_name, AgentErrorCode.EMPTY_RESULT,
            message, quality={'batch_rows': coverage})
    item.status = ObservationStatus.PARTIAL
    item.message = message
    item.warnings.append(message)
    item.quality['batch_rows'] = coverage
    item.data = retained
    item.provenance = replace(item.provenance, output_digest=EvidenceLedger.output_digest(retained))
    item.formatted = ''
    return item


def verified_mixed_admet(item: ToolResult, expected_input: str) -> bool:
    """A plan-bound batch with both failed rows and intact predictions may be displayed."""
    if (item.tool_name != 'admet_predictor' or item.status != ObservationStatus.PARTIAL or item.success
            or not isinstance(expected_input, str) or not isinstance(item.provenance, ToolProvenance)
            or item.provenance.tool_name != item.tool_name
            or item.provenance.demo_mode or item.provenance.fallback_used
            or not item.provenance.input_digest or not item.quality.get('evidence_id')
            or item.quality.get('validated') is False):
        return False
    from src.admet.predictor import ADMETPredictor
    from src.agent.tooling.analysis_contract import ADMETOutput
    try:
        ADMETOutput.model_validate(vars(item))
        states = {row.get('status') for row in item.data or []}
        if (len(states) < 2 or 'succeeded' not in states
                or not states <= {'succeeded', 'failed', 'invalid_input', 'unavailable'}):
            return False
        smiles = expected_input.splitlines()
        ADMETPredictor._validate_batch_rows(item.data, smiles, [
            f'molecule-{i:03d}' for i in range(1, len(smiles) + 1)])
        return item.provenance.output_digest == ADMETPredictor._provenance(smiles, item.data)['output_digest']
    except (ValueError, TypeError):
        return False


def is_partial_family_activity(result: ToolResult) -> bool:
    return (result.tool_name == "activity_predictor" and result.status == ObservationStatus.PARTIAL
            and (not result.success or (isinstance(result.data, list) and any(
                isinstance(row, dict) and any(key in row for key in (
                    "family_id", "predicted_pIC50", "activity_probability", "activity_class"))
                for row in result.data))))


def is_valid_canonical_activity_batch(result: ToolResult) -> bool:
    """Legacy canonical partial checkpoints require an explicit, valid schema."""
    from src.agent.validators.domain_validators import ActivityResultValidator

    rows = result.data
    if not isinstance(rows, list) or not rows or not all(
        isinstance(row, dict) and row.get("task_type") in {"regression", "classification"}
        for row in rows
    ):
        return False
    if not any(row.get("success") is True for row in rows):
        return False  # Validly represented failures are not observed predictions.
    try:
        return ActivityResultValidator().validate(result) is None
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def partial_activity_error(result: ToolResult) -> str | None:
    from src.activity.family_contract import resolve_activity_family
    from src.agent.validators.domain_validators import ActivityResultValidator

    if (result.tool_name != "activity_predictor"
            or result.status != ObservationStatus.PARTIAL or result.error is not None):
        return "Not an error-free partial family activity observation"
    if (any(result.quality.get(key, False) is not False for key in ("demo_mode", "fallback_used"))
            or (result.provenance is not None
                and (result.provenance.demo_mode or result.provenance.fallback_used))):
        return "Partial activity observation lacks real model provenance"
    rows = result.data
    if not isinstance(rows, list) or not rows:
        return "Partial activity observation contains no prediction rows"
    try:
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("smiles"), str)
                    or not row["smiles"].strip() or not isinstance(row.get("family_id"), str)
                    or not row.get("requested_target")
                    or resolve_activity_family(row["requested_target"]) != row["family_id"]):
                return "Partial activity observation contains an invalid family row"
        invalid = ActivityResultValidator().validate(result)
        if invalid:
            return invalid
    except (TypeError, ValueError, KeyError, AttributeError):
        return "Partial activity observation contains invalid model provenance"
    if not any(type(row.get(key)) in (int, float) for row in rows
               for key in ("predicted_pIC50", "activity_probability")):
        return "Partial activity observation contains no observed predictions"
    return None


def has_usable_observation(result: ToolResult) -> bool:
    """Retain existing success handling; explicitly validate false-partial rows."""
    if result.error is not None or result.status not in {
        ObservationStatus.SUCCEEDED, ObservationStatus.PARTIAL,
    }:
        return False
    if is_partial_family_activity(result):
        return partial_activity_error(result) is None
    return result.success is True


def format_activity_observations(result: ToolResult) -> str:
    """Render only validated rows, never revive a failed tool's arbitrary prose."""
    if partial_activity_error(result) is not None:
        return ""

    def cell(value):
        if value is None:
            return "不可用"
        return escape(str(value)).replace("|", "\\|").replace("`", "\\`").replace("\n", " ").replace("\r", " ")

    lines = ["## 分子活性模型预测（非实验结论）", "状态：部分完成；原始预测保留，逐项检查排序资格。",
             "| 候选 | SMILES | 活性分类 | 活性概率 | 预测 pIC50 | 结果状态 |",
             "|---|---|---|---|---|---|"]
    for row in result.data:
        if row.get("classification_regression_consistent") is False:
            detail = "计算完成；分类与回归不一致，需复核；未用于活性排序"
        elif row.get("success") is True:
            detail = "检查通过；可用于活性排序"
        elif row.get("status") == "partial":
            detail = "部分阶段未完成；未用于活性排序"
        else:
            detail = "未得到可用预测；未用于活性排序"
        lines.append("| " + " | ".join(cell(value) for value in (
            row.get("candidate_id"), row.get("smiles"), row.get("activity_class"),
            row.get("activity_probability"), row.get("predicted_pIC50"), detail,
        )) + " |")
    lines.append("分类概率阈值：0.5；回归标签阈值：pIC50 5.0。冲突未通过修改预测值或阈值消除。")
    return "\n".join(lines)
