"""User-facing clarification and bounded failure messages for scientific decisions."""
import re

from src.agent.persistence.redaction import contains_sensitive_text
from src.agent.utils.validators import InputValidator

from .decision_inputs import MOLECULAR_INPUT_TOOLS


GENERIC = '需要补充或确认输入；本次任务尚未完成，请核对原始分子或靶点信息。'
UNAVAILABLE = 'SMILES 校验暂不可用，无法判断当前结构是否有效；本次任务尚未完成，请稍后重试。'
# Clarification is on the control path, not the scientific worker. Avoid expensive
# parsing here; long inputs keep the neutral prompt and existing tool boundaries.
MAX_EXPLANATION_INPUT_BYTES = 256


def checked_clarification_question(value):
    """Validate text of a structured clarification. This never grants a tool call."""
    from .ordinary_chat_policy import scan_claim_risks
    if (type(value) is not str or not 0 < len(value) <= 1000 or contains_sensitive_text(value)
            or scan_claim_risks(value) or re.search(r'https?://|凭据|密钥|密码|password|api[ _-]?key', value, re.I)
            or not any(char.isalpha() for char in value)):
        return None
    return value.strip()


def scientific_clarification(query, required_tools):
    """Explain only validated molecular obligations; never echo query/question/exception."""
    if not MOLECULAR_INPUT_TOOLS.intersection(required_tools):
        return GENERIC
    if not isinstance(query, str) or len(query.encode('utf-8')) > MAX_EXPLANATION_INPUT_BYTES:
        return GENERIC
    try:
        from rdkit import rdBase
        # RDKit parse diagnostics can echo the entire input to stderr.
        with rdBase.BlockLogs():
            analysis = InputValidator().analyze_molecular_input(query)
    except Exception:
        return UNAVAILABLE
    if not analysis.validation_available or any(
            candidate.validation == 'unavailable' for candidate in analysis.candidates):
        return UNAVAILABLE
    invalid = [candidate for candidate in analysis.candidates if candidate.validation == 'invalid']
    # A rejected Markdown-wrapped token is formatting evidence, not a molecule diagnosis.
    if any('`' not in candidate.value for candidate in invalid):
        return ('输入中的 SMILES 无效，未通过 RDKit 结构校验；请检查完整结构后重新提交。'
                '本次任务尚未完成，不会将结构片段或替代分子作为原始输入的计算结果。')
    if invalid:
        return ('输入格式需要确认；请提供不含 Markdown 标记的完整 SMILES。'
                '本次任务尚未完成，不能从可解析的片段推断完整结构有效。')
    if not analysis.candidates:
        return '未识别到可校验的分子结构；请提供完整的 SMILES。本次任务尚未完成。'
    return GENERIC


def has_valid_molecular_input(query, required_tools, *, max_bytes=MAX_EXPLANATION_INPUT_BYTES):
    """Check whole candidates, applying the short input limit for clarification by default."""
    if not MOLECULAR_INPUT_TOOLS.intersection(required_tools):
        return False
    if not isinstance(query, str) or (max_bytes is not None and len(query.encode('utf-8')) > max_bytes):
        return False
    try:
        from rdkit import rdBase
        with rdBase.BlockLogs():
            analysis = InputValidator().analyze_molecular_input(query)
    except Exception:
        return False
    return bool(analysis.validation_available and analysis.candidates and not analysis.blocks_execution)


DECISION_FAILURE_MESSAGES = {
    'draft_subject_mismatch': '无法核对改写中的分子或任务，请明确需要保留的对象和要求。',
    'answer_length_mismatch': '模型未能按要求的句数完成回答，请重试。',
    'content_review_requires_chat_finish': '模型在复核时没有返回修订后的回答，请重试。',
    'unsupported_split_claim': '现有信息不足以断定训练与测试样本的重叠或新骨架的覆盖情况，本次解释未通过核对。',
    'decision_runtime_failed': (
        '智能体决策未完成；请先在模型设置中运行连接测试，并确认模型支持工具调用或结构化输出。'
    ),
    'model_decision_unavailable': (
        '模型未能完成 Agent 决策；请先在模型设置中运行连接测试，并确认模型支持工具调用或结构化输出。'
    ),
    'model_authentication_failed': '模型服务返回 HTTP 401。请在模型设置中核对凭据并运行连接测试。',
    'model_payment_required': '模型服务返回 HTTP 402。请核对模型服务的计费状态和可用额度。',
    'model_service_unavailable': '模型服务返回 HTTP 503，暂时不可用，请稍后重试。',
    'invalid_decision_schema': (
        '模型返回的决策格式不符合 MedChat 协议；请更换支持工具调用或结构化输出的模型。'
    ),
    'pi_terminal_missing': (
        '模型未返回可验证的终止决策；请在模型设置中确认 Agent 协议兼容性。'
    ),
    'decision_request_failed': (
        '智能体决策接口不可用；请检查模型服务是否运行，以及模型地址和名称是否正确。'
    ),
    'docking_proposal_budget_exhausted': '本轮模型请求预算不足，无法准备确认单。尚未提交对接任务。',
    'model_budget_exhausted': (
        '模型未在请求预算内完成智能体决策；请缩短请求或调整模型上下文设置。'
    ),
    'task_deadline_exceeded': (
        '模型决策超时；请检查本地模型服务是否运行，或稍后重试。'
    ),
    'activity_target_conflict_or_unknown': (
        '活性预测的靶点或物种不受支持、存在冲突或不明确；本次未进行活性预测。'
    ),

    'tool_budget_exhausted': '本轮工具调用次数已用完，请继续处理尚未完成的项目。',
    'decision_input_budget_exceeded': '完整上下文超过输入预算，已停止后续模型调用；请缩小本轮范围。',
    'ordinary_intent_timeout': '模型未在时限内完成意图判断，请稍后重试。',
    'ordinary_intent_invalid': '模型返回了无法验证的意图判断，请重新提交。',
    'ordinary_intent_unavailable': '当前模型无法提供意图判断，请检查模型设置后重试。',
    'selection_capability_unavailable': '当前没有可用工具处理这项分析，请检查工具状态。',
}
