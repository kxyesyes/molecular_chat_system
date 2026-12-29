"""Complete educational requests, never permission to execute named science."""
import re

from .activity_training_request import ACTIVITY_TRAINING_QUESTION
from .docking_intent import IMPERATIVE_BIE


_TOPIC = (
    r'(?:ADMET|ADME|(?:药物)?分子设计|药物设计|分子对接|反向寻靶|'
    r'理化性质|类药性|分子活性|(?:分配系数\s*)?logP|logD|TPSA|QED|分子量|'
    r'氢键(?:供体|受体)?|hydrogen\s+bond(?:s|ing|\s+(?:donors?|acceptors?))?|'
    r'(?:drug|molecular)\s+design|molecular\s+docking|'
    r'pIC50|IC50|活性概率|活性分类|分类(?:与|和)回归不一致|'
    r'activity\s+(?:probability|classification)|'
    r'classification(?:/|\s+and\s+)regression\s+(?:disagreement|inconsistency))'
)
_EXPLANATION = re.compile(
    rf'(?:(?:请\s*)?(?:简单\s*|用(?:通俗|简单|易懂)的?(?:中文|语言|话)\s*)?(?:什么是|解释(?:一下)?|介绍(?:一下)?|'
    rf'what\s+(?:is|are)\s+|(?:please\s+)?explain\s+)\s*(?:the\s+)?{_TOPIC}'
    rf'\s*(?:是什么意思|是什么|的含义|的概念|意味着什么|'
    rf'在药物设计中(?:是)?(?:什么意思|什么|有何意义)|(?:在药物(?:设计|研发)中)?的(?:作用|用途))?|'
    rf'{_TOPIC}\s*(?:是什么|是什么意思)|'
    rf'what\s+does\s+(?:the\s+)?{_TOPIC}\s+mean)', re.I,
)
# A ban on predictions can accompany a discussion, a table read or unrelated work.
# It limits authorization, without prescribing the topic or wording of the question.
_DECLINE = rf'(?:也)?(?:请)?(?:先|暂时)?(?:不要|不用|无需|不必|{IMPERATIVE_BIE})'
_REPEAT = r'(?:再|重新|再次)'
_DECLINE_ACTION = rf'{_DECLINE}{_REPEAT}?'
_DECLINE_EN = r'(?:please\s+)?(?:do\s+not|don[’\x27]t)\s+'
_NO_PREDICTION = (
    rf'{_DECLINE_ACTION}预测(?:任何分子)?|'
    rf'{_DECLINE_EN}(?:rerun\s+predictions|predict(?:\s+any\s+molecules)?)')
# Only operation restrictions constrain a proposed computation. Formatting
# instructions and cautions about interpreting predictions do not.
_COMPUTE_ACTION = r'(?:[计重]?算|运行科学工具)'
_RERUN_EN = rf'{_DECLINE_EN}(?:recalculate|recompute|rerun(?:\s+(?:tools|predictions|calculations))?)'
_COMPUTATION_BAN = re.compile(rf'{_NO_PREDICTION}|{_DECLINE_ACTION}{_COMPUTE_ACTION}|{_RERUN_EN}', re.I)
COMPUTATION_RESTRICTION = re.compile(
    _COMPUTATION_BAN.pattern + r'|(?:请\s*)?(?:只|仅)解释(?:判断依据|概念|原理)', re.I,
)
_RERUN_LIMIT = re.compile(rf'{_DECLINE}(?:{_REPEAT}(?:预测|{_COMPUTE_ACTION})|重算)|{_RERUN_EN}', re.I)
# Only guard direct execution bans. Action words elsewhere never decide intent.
_DECLINED_ACTION = re.compile(r'计算|预测|运行|执行|提交|开始|保存|重算|对接(?!预检)|calculate|predict|submit', re.I)

_READ_ONLY = re.compile(
    COMPUTATION_RESTRICTION.pattern + '|'
    r'(?:请\s*)?(?:不要|不用|无需|不必)举(?:具体(?:分子)?)?的?例子|'
    r'(?:也)?(?:请)?不要把预测当作实验结论|'
    r'(?:model\s+)?predictions?\s+are\s+not\s+experimental\s+(?:results?|conclusions?)', re.I,
)
_KI = re.compile(r'(?<![a-z0-9_])K(?:_?i|ᵢ)(?![a-z0-9_])|抑制常数|Cheng[– -]Prusoff', re.I)
_IC50 = re.compile(r'(?<![a-z0-9_])IC(?:50|₅₀)(?![a-z0-9_])|半数抑制浓度', re.I)


def declines_execution(clause, restriction):
    """Check the object of an explicit restriction, never infer a requested action."""
    from .consultation_request import TOOL_USE
    action = restriction.lstrip()
    return bool(COMPUTATION_RESTRICTION.search(clause) or _DECLINED_ACTION.match(action) or TOOL_USE.match(action))


def ki_assay_topic(query):
    """Identify an assay topic only. Pi decides whether to explain, estimate or defer."""
    return bool(_KI.search(query) and (_IC50.search(query) or re.search(
        r'(?<![a-z])K_?m(?![a-z])|\[S\]|底物|\bsubstrate\b', query, re.I)))


def _ki_consultation(query):
    if not ki_assay_topic(query) or not _IC50.search(query):
        return False
    from .consultation_request import mentions_assay_concentration
    from src.agent.scientific_session.decision_inputs import has_explicit_molecule
    from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
    return (mentions_assay_concentration(query) and not external_operation_requested(query)
            and not has_explicit_molecule(query) and not set(named_analysis_tools(query)) - {'activity_predictor'}
            and not re.search(r'预测|训练|\b(?:predict|train)\b', query, re.I))


def generation_restricted(query):
    """Use the generation contract to interpret the scope of a prohibition."""
    from ..planning.request_parsing import REQUEST_PROHIBITION, request_clauses
    from .generation_request import has_generation_intent
    for part in request_clauses(query):
        restriction = re.search(REQUEST_PROHIBITION, part, re.I)
        if restriction:
            restricted = part[restriction.end():].strip().rstrip('，,。;；!！?？.')
            if has_generation_intent(restricted):
                return True
    return False


def parent_design_restricted(query):
    """A stop on editing the parent applies even when no output count follows it."""
    from ..planning.request_parsing import REQUEST_PROHIBITION
    return generation_restricted(query) or bool(re.search(
        rf'(?:{REQUEST_PROHIBITION}|不|停止)\s*(?:再)?\s*(?:优化|改造)|'
        r"\b(?:not|never|don't)\s+(?:\w+\s+){0,3}optimi[sz](?:e|ing)\b", query, re.I))


def masked_planning_query(query):
    """Mask labeled structures before reviewing a no-generation request.

    The masked text is for the provider only. It never replaces the original
    input for admission, tool dispatch, local history or structure validation.
    """
    from ..tools.molecular_input import _MARKER
    if not isinstance(query, str) or not _MARKER.search(query) or not generation_restricted(query):
        return None
    from ..utils.validators import InputValidator
    analysis = InputValidator().analyze_molecular_input(query)
    if (analysis.blocks_execution or not analysis.labeled_candidates
            or len(analysis.candidates) != len(analysis.labeled_candidates)):
        return None
    masked = query
    for candidate in analysis.labeled_candidates:
        masked = re.sub(_MARKER.pattern + re.escape(candidate.value), '（用户已提供，本轮未分析结构）',
                        masked, count=1, flags=_MARKER.flags)
    if _MARKER.search(masked):
        return None
    return masked


def computation_restricted(query):
    """Only a standalone restriction applies to the entire proposed computation."""
    from .consultation_request import tool_free_consultation_requested
    return (tool_free_consultation_requested(query)
            or any(COMPUTATION_RESTRICTION.fullmatch(part) or re.fullmatch(rf'不{_COMPUTE_ACTION}', part)
                   for part in _concept_clauses(query)))


def prediction_restricted(query):
    """Keep a global prohibition separate from an excluded row or endpoint."""
    return any(re.fullmatch(_NO_PREDICTION, part, re.I) for part in _concept_clauses(query))


def needs_scope_review(query):
    """A restriction on rerunning work is not an answer about the rest of the request."""
    if not prediction_restricted(query):
        return False
    from ..scientific_session.web_requirements import controlled_operation_requested, external_operation_requested
    from ..planning.request_parsing import positive_intent_text
    return not (external_operation_requested(query) or controlled_operation_requested(positive_intent_text(query)))


def unscoped_computation_ban(discussion):
    """A restriction on new work cannot be assigned to old results by quoting only its prefix."""
    return any(not _RERUN_LIMIT.fullmatch(m[0]) for m in _COMPUTATION_BAN.finditer(discussion))


def activity_report_candidate(query):
    """Keep a complete suffix after one standalone rerun limit for synchronous callers only."""
    if not _RERUN_LIMIT.search(query) or unscoped_computation_ban(query):
        return None
    from ..planning.request_parsing import request_clause_parts, positive_intent_text, without_past_result_actions
    from ..activity_evidence_inspection import requires_activity_evidence, rerun_prohibited
    from ..scientific_session.decision_inputs import has_explicit_molecule
    from ..scientific_session.web_requirements import (
        controlled_operation_requested, external_operation_requested, named_analysis_tools,
        readonly_operation_text)
    from .descriptor_request import SINGLE_PROFILE_ACTION
    from .generation_request import has_generation_intent

    offset = 0
    for clause, boundary in request_clause_parts(query):
        start = offset
        offset += len(clause) + len(boundary)
        if not _RERUN_LIMIT.fullmatch(clause.strip()):
            continue
        report, work = query[:offset], query[offset:].strip()
        if (not query[:start].strip() or not work or _RERUN_LIMIT.search(work) or not rerun_prohibited(report)
                or not has_explicit_molecule(work) or has_explicit_molecule(report)):
            return None
        positive = without_past_result_actions(positive_intent_text(report))
        if (controlled_operation_requested(positive) or external_operation_requested(report)
                or re.search(r'PMID\s*[:：#]?\s*\d', positive, re.I) or discussion_requests_generation(positive)
                or has_generation_intent(work) or not readonly_operation_text(work, review_limits=True)):
            return None
        topics = set(named_analysis_tools(positive))
        if topics - {'activity_predictor', 'candidate_ranker'}:
            return None
        if (topics or prediction_restricted(report)) and (
                not requires_activity_evidence(report) or SINGLE_PROFILE_ACTION.search(positive)):
            return None
        return report, work
    return None


def discussion_requests_generation(positive):
    """Check complete clauses so that later prose cannot conceal a separate generation request."""
    from .generation_request import has_generation_intent
    return any(has_generation_intent(part) for part in _concept_clauses(positive))


def _concept_clauses(query):
    return [clause.strip() for clause in re.split(
        r'[，,；;。!?！？\n]|\.(?=\s|$)', query) if clause.strip()]


def _definition(clause):
    return _EXPLANATION.fullmatch(clause) or ACTIVITY_TRAINING_QUESTION.fullmatch(clause)


def standalone_definition(query):
    """Only definitions and prohibitions, without any record-dependent clauses."""
    clauses = [part for part in _concept_clauses(query) if not _READ_ONLY.fullmatch(part)]
    return bool(clauses) and all(_definition(part) for part in clauses)


def is_concept_explanation(query):
    """All clauses must explain known concepts or forbid execution.

    Do not strip arbitrary negative tails: a concept prefix must not hide a
    candidate, requested value, prior-result reference or another operation.
    """
    if not isinstance(query, str):
        return False
    if _ki_consultation(query):
        return True
    return standalone_definition(query)
