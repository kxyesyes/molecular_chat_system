"""Bounded comparison of accepted observations, never a scientific executor.

Follow-ups use the preceding turn. An explicit batch reference may select
an older delivered activity record from the same socket.
"""
from collections.abc import Mapping
from copy import deepcopy
from html import escape
import json
import math
import re

from src.agent.contracts.comparison_presentation import ACTIVITY_RANKINGS, ActivityFilter
from src.agent.persistence.redaction import contains_secret_material
from src.agent.utils.validators import InputValidator


MAX_CANDIDATES = 16
MAX_EVIDENCE_BYTES = 262144


def comparison_tools(query):
    """Recognize explicit multi-endpoint comparisons, not open-ended design."""
    from src.agent.planning.request_parsing import positive_intent_text, wants_admet, wants_activity
    from src.agent.contracts.generation_request import requests_structural_modification
    from src.agent.planning.comparison_request import COMPARISON_PROPERTY_TERMS
    positive = positive_intent_text(query)
    if (not re.search(r"比较|对比|\bcompare\b", positive, re.I)
            or not wants_activity(query)
            or requests_structural_modification(positive)
            or re.search(r"生成|设计|优化|对接|反向|寻靶|靶点搜索|靶点检索|"
                         r"\b(?:generate|design|optimi\w*|dock\w*|reverse)\b", positive, re.I)):
        return ()
    tools = []
    if COMPARISON_PROPERTY_TERMS.search(positive):
        tools.append("property_calculator")
    if wants_admet(query):
        tools.append("admet_predictor")
    return tuple(tools + ["activity_predictor"]) if tools else ()


def ranking_requested(query):
    """Share positive evidence-ordering intent between planning and display."""
    from src.agent.planning.request_parsing import positive_intent_text
    return bool(re.search(r"排序|\brank\b", positive_intent_text(query), re.I))


def _canonical(smiles):
    from rdkit import Chem
    if not isinstance(smiles, str) or not smiles:
        return None
    molecule = Chem.MolFromSmiles(smiles)
    return Chem.MolToSmiles(molecule) if molecule is not None else None


def comparison_structures(query):
    """Use the same complete molecular fields as Web dispatch before deduplication."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.agent.tools.molecular_input import parse_molecular_smiles
    from src.agent.tools.activity_input import parse_activity_input
    parser = BaseMolecularTool('comparison', '')
    try:
        values = parse_molecular_smiles(query, parser)
    except ValueError:
        values = parse_activity_input(query, parser)[1]
    return tuple(values) if 1 <= len(values) <= MAX_CANDIDATES else ()


def _requested_smiles(query):
    identity = InputValidator().analyze_molecular_input(query)
    if identity.blocks_execution or len(identity.valid_smiles) > MAX_CANDIDATES:
        return []
    try:
        values = comparison_structures(query)
    except ValueError:
        # Preserve the original evidence binding for older, unstructured
        # activity-only records. New comparisons require complete fields.
        values = identity.valid_smiles
    return list(dict.fromkeys(_canonical(value) for value in values))


def _observations(result, tools):
    if not isinstance(result, Mapping) or not isinstance(result.get("tool_result_sequence"), list):
        return []
    # Copy structured observations only. Formatted/message/assistant text is not
    # an evidence source, including on failed tools.
    fields = ("tool_name", "status", "success", "data", "error", "warnings", "quality", "provenance")
    return [{key: deepcopy(item.get(key)) for key in fields}
            for item in result["tool_result_sequence"]
            if isinstance(item, dict) and item.get("tool_name") in tools]


def _bounded(value):
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        return len(text.encode("utf-8")) <= MAX_EVIDENCE_BYTES and not contains_secret_material(text)
    except (TypeError, ValueError, RecursionError):
        return False


def _accepted(item):
    quality, provenance = item.get("quality"), item.get("provenance")
    return (item.get("status") in {"succeeded", "partial"}
        and (item.get("status") == "partial" or item.get("success") is True)
        and item.get("error") is None
        and isinstance(quality, dict) and quality.get("validated") is True
        and bool(quality.get("evidence_id"))
        and isinstance(provenance, dict) and bool(provenance.get("input_digest"))
        and provenance.get("tool_name") == item.get("tool_name")
        and provenance.get("demo_mode") is False and provenance.get("fallback_used") is False
        and not quality.get("demo_mode") and not quality.get("fallback_used"))


def _aligned_rows(item, smiles):
    rows = item.get("data")
    if not isinstance(rows, list) or len(rows) != len(smiles) or not all(isinstance(row, dict) for row in rows):
        return None
    identities = [_canonical(row.get("smiles")) for row in rows]
    if None in identities or len(set(identities)) != len(identities) or set(identities) != set(smiles):
        return None
    if any(row.get("canonical_smiles") is not None
           and _canonical(row["canonical_smiles"]) != identity for row, identity in zip(rows, identities)):
        return None
    return dict(zip(identities, rows))


def _checked_prediction_smiles(query, inputs, item):
    """Revalidate an admitted row against its actual input and model provenance."""
    from types import SimpleNamespace
    from src.agent.tools.activity_input import activity_target, requested_activity_species
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool

    if type(inputs) is not dict or not _bounded(inputs) or inputs.get('query') != query:
        return []
    structures = inputs.get('smiles')
    if type(structures) is not list or len(structures) != 1 or not isinstance(query, str):
        return []
    try:
        target = activity_target(query, lambda value: _canonical(value) is not None)
        expected = dict(query=query, target=target, smiles=structures)
        if species := requested_activity_species(query):
            expected['model_request'] = dict(species=species)
    except ValueError:
        return []
    if (not target or inputs != expected or not ActivityPredictorTool().validate_checkpoint_result(
            inputs, SimpleNamespace(data=item['data']))):
        return []
    return [_canonical(structures[0])]


def accepted_activity_evidence(result, query, session_id, *, prediction_input=None):
    """Detach one accepted activity batch with exact structure/target binding."""
    if (not isinstance(result, Mapping) or not isinstance(session_id, str)
            or not session_id or not result.get("trace_id")):
        return None
    observations = _observations(result, ("activity_predictor",))
    if len(observations) != 1 or not _bounded(observations) or not _accepted(observations[0]):
        return None
    item = observations[0]
    smiles = (_requested_smiles(query) if prediction_input is None
              else _checked_prediction_smiles(query, prediction_input, item))
    rows = _aligned_rows(item, smiles)
    if not smiles or rows is None:
        return None
    from src.agent.tools.activity_input import activity_target
    from src.activity.family_contract import resolve_activity_family
    try:
        # Use the same target grammar as the producing activity tool. Generic
        # design target selection interprets "排除原因" as target negation.
        target = activity_target(query, lambda value: _canonical(value) is not None)
        family = resolve_activity_family(target)
        if any(row.get("family_id") != family
               or resolve_activity_family(row.get("requested_target")) != family for row in rows.values()):
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    record = {"session_id": session_id, "trace_id": result["trace_id"],
              "query": query, "smiles": smiles, "observations": observations}
    if prediction_input is not None:
        # Facts only. Never persist pending actions or an authorization token here.
        record["prediction_input"] = deepcopy(prediction_input)
    return record


def rechecked_activity_evidence(record, session_id):
    """Read the same accepted inputs, including pronouns without literal structures."""
    if (not session_id or not isinstance(record, dict) or record.get('session_id') != session_id
            or not isinstance(record.get('query'), str)
            or 'prediction_input' in record and type(record['prediction_input']) is not dict):
        return None
    evidence = accepted_activity_evidence(
        {'trace_id': record.get('trace_id'), 'tool_result_sequence': record.get('observations')},
        record['query'], session_id, prediction_input=record.get('prediction_input'))
    if evidence and 'prediction_input' in record and evidence['smiles'] != record.get('smiles'):
        return None
    return evidence


def accepted_generated_activity_evidence(result, candidates, query, session_id):
    """Bind an accepted activity batch to the verified generated candidate set."""
    if (not isinstance(result, Mapping) or not isinstance(candidates, dict) or not session_id
            or candidates.get('session_id') != session_id or candidates.get('trace_id') != result.get('trace_id')
            or candidates.get('generation_scope_verified') is not True):
        return None
    rows = candidates.get('candidates')
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_CANDIDATES:
        return None
    smiles = [_canonical(row.get('canonical_smiles')) if isinstance(row, dict) else None for row in rows]
    if None in smiles or len(set(smiles)) != len(smiles):
        return None
    observations = _observations(result, ('activity_predictor',))
    if len(observations) != 1 or not _bounded(observations):
        return None
    item = observations[0]
    aligned = _aligned_rows(item, smiles)
    if not _accepted(item) or aligned is None:
        return None
    from src.agent.tools.activity_input import activity_target
    from src.activity.family_contract import resolve_activity_family
    from src.agent.activity_evidence_inspection import valid_inspection_evidence
    try:
        family = resolve_activity_family(activity_target(query, lambda value: _canonical(value) is not None))
        if any(row.get('family_id') != family or resolve_activity_family(row.get('requested_target')) != family
               for row in aligned.values()):
            return None
    except (ValueError, TypeError, AttributeError):
        return None
    evidence = {'session_id': session_id, 'trace_id': result['trace_id'], 'query': query,
                'smiles': smiles, 'observations': observations}
    return evidence if valid_inspection_evidence(evidence) else None


def _exclusion(row):
    from src.activity.prediction_service import summarize_predictions
    if row.get("classification_regression_consistent") is False:
        return "分类与回归不一致，需复核"
    if row.get("status") != "passed" or row.get("success") is not True:
        return "预测未通过检查或阶段失败"
    try:
        if summarize_predictions([row])["status"] == "passed":
            return None
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    return "pIC50、单位、一致性或模型来源未通过检查"


def _cell(value):
    return escape(str(value)).replace("|", "\\|").replace("`", "&#96;").replace("\n", " ").replace("\r", " ")


def activity_groups(smiles, activity, operation="排序"):
    """Partition a bound display once by the same rules for ordering and inspection."""
    eligible, excluded = [], []
    for smi in smiles:
        row = activity.get(smi)
        reason = _exclusion(row) if row is not None else "缺少可对应的已接受活性证据或靶点来源"
        if reason:
            excluded.append((smi, reason))
        else:
            eligible.append(row)
    # Do not compare unrelated model requests, even within the same family.
    identities = {row["provenance"]["request"]["identity"] for row in eligible}
    if len(identities) > 1:
        excluded.extend((_canonical(row["smiles"]), f"模型请求来源不同，不能直接{operation}") for row in eligible)
        eligible = []
    return eligible, excluded


def activity_selection(eligible, ranking, condition):
    """Filter checked predictions and preserve source order for ties."""
    if condition:
        eligible = [row for row in eligible if condition.matches(row)]
    if ranking:
        eligible = sorted(eligible, key=lambda row: row[ranking.field], reverse=ranking.descending)
    return eligible


def rank_recorded_activity(record, order, session_id, *, ranking='pic50_desc', condition=None):
    """Rebind the source before reporting exclusions, including invalid raw values."""
    from .activity_evidence_inspection import valid_inspection_evidence
    if not session_id or not isinstance(record, dict) or record.get('session_id') != session_id:
        return None
    evidence = rechecked_activity_evidence(record, session_id)
    if not evidence or len(order) != len(evidence['smiles']) or set(order) != set(evidence['smiles']):
        return None
    if ranking not in tuple(ACTIVITY_RANKINGS) and not (ranking == 'input' and condition):
        return None
    view = _render(order, evidence['observations'], evidence['trace_id'], ('activity_predictor',),
                   ranking=ACTIVITY_RANKINGS.get(ranking), condition=condition, reused=True)
    if valid_inspection_evidence(evidence):
        view['activity_evidence'] = evidence
    return view


def _render(smiles, observations, trace_id, tools, *, ranking=ACTIVITY_RANKINGS['pic50_desc'],
            reused=False, activity_bound=True, condition=None):
    by_tool, issues, aligned = {}, [], {}
    for tool in tools:
        found = [item for item in observations if item["tool_name"] == tool]
        item = found[0] if len(found) == 1 else None
        by_tool[tool] = item
        rows = _aligned_rows(item, smiles) if item is not None else None
        if item is None or not _accepted(item) or rows is None:
            issues.append(f"{tool}：不可用、未接受或候选未一一对应")
        else:
            aligned[tool] = rows
            if item["status"] == "partial":
                issues.append(f"{tool}：部分完成")
    activity = aligned.get("activity_predictor", {}) if activity_bound else {}
    operation = "排序" if ranking else "比较"
    eligible, excluded = activity_groups(smiles, activity, operation)
    eligible = activity_selection(eligible, ranking, condition)
    if ranking:
        criterion = ranking.label + ("降序" if ranking.descending else "升序")
    matched = None
    description = ''
    if condition:
        matched = [_canonical(row['smiles']) for row in eligible]
        description = f"展示条件为 {condition.description()}，符合条件 {len(matched)}/{len(smiles)}。"
    title = "多指标比较与活性证据排序" if ranking else "多指标比较"
    if condition and len(tools) == 1 and not ranking:
        title = "活性结果筛选（复用上一轮）" if reused else "活性结果筛选"
    if ranking and len(tools) == 1:
        title = "活性证据排序（复用上一轮）" if reused else "活性证据排序"
    order = f"按{criterion}排列，相同数值并列。" if ranking else "按输入顺序展示。"
    lines = [title, "",
        "标准：仅使用状态 passed、分类与回归一致且模型来源与有限 pIC50 通过检查的候选，" + order + description,
        ("性质和 ADMET 仅作描述性信息与风险提示，不参与隐藏加权；缺失 ADMET 不删除已验证活性行。"
         if len(tools) > 1 else "") + "模型预测非实验结论。", "",
        ("| 排名 " if ranking else "") + "| SMILES | 靶点 | 活性分类 | 活性概率 | 预测 pIC50 |",
        ("|---" if ranking else "") + "|---|---|---|---|---|"]
    last, rank = None, 0
    for index, row in enumerate(eligible, 1):
        values = (row["smiles"], row.get("requested_target"), row.get("activity_class"),
                  row.get("activity_probability"), row["predicted_pIC50"])
        if ranking:
            if row[ranking.field] != last:
                rank = index
            last = row[ranking.field]
            values = (rank, *values)
        lines.append("| " + " | ".join(_cell(value) for value in values) + " |")
    if not eligible:
        lines.append("通过检查的预测中没有符合条件的候选。" if condition else
                     f"无可用候选参与活性{operation}；未推测任何缺失数值。")
    if any(tool != "activity_predictor" for tool in tools):
        show_properties = "property_calculator" in tools
        show_admet = "admet_predictor" in tools
        columns = ["SMILES"]
        if show_properties:
            columns.extend(["分子量 (Da)", "logP", "TPSA", "QED"])
        if show_admet:
            columns.append("ADMET 风险提示（描述性）")
        lines.extend(["", "| " + " | ".join(columns) + " |", "|" + "---|" * len(columns)])
        for smi in smiles if matched is None else matched:
            properties = aligned.get("property_calculator", {}).get(smi, {}).get("properties", {})
            admet_row = aligned.get("admet_predictor", {}).get(smi, {})
            admet = admet_row.get("admet", {})
            risk = "不可用，未通过检查"
            if admet_row.get("status", "succeeded") == "succeeded" and isinstance(admet, dict) and admet:
                risk = f"风险提示 {admet.get('risk_count', '不可用')}/{admet.get('total_endpoints', '不可用')}；详见原始端点"
            values = [smi]
            if show_properties:
                values.extend(properties.get(key, "不可用") for key in ("molecular_weight", "logp", "tpsa", "qed"))
            if show_admet:
                values.append(risk)
            lines.append("| " + " | ".join(_cell(value) for value in values) + " |")
    lines.extend(["", "排除原因："])
    from .activity_evidence_inspection import valid_inspection_evidence
    raw_available = bool(excluded and activity and valid_inspection_evidence(
        {"observations": [by_tool["activity_predictor"]]}))
    for smi, reason in excluded:
        row = activity.get(smi) or {}
        note = f"- `{_cell(smi)}`：{reason}。"
        if raw_available and row.get("classification_regression_consistent") is False:
            note += (f"原始活性概率 {_cell(row['activity_probability'])}，"
                     f"预测 pIC50 {_cell(row['predicted_pIC50'])}。")
        lines.append(note)
    if not excluded:
        lines.append("全部候选通过一致性和来源检查。" if condition else
                     "无候选被排除：全部候选通过检查；不因用户提到‘另外的候选’而虚构排除。")
    if issues:
        lines.extend(["", "部分完成，并非全部请求的证据可用：", *issues])
    # Capture the concise view before technical source footers and raw JSON.
    # The first two policy paragraphs are replaced explicitly, not removed from
    # arbitrary model/tool prose. Accepted rows, ranking and exclusions are shared.
    labels = {'property_calculator': '分子性质', 'admet_predictor': 'ADMET 预测',
              'activity_predictor': '活性预测'}
    summary_order = (f'按通过一致性检查的{criterion}排列，相同数值并列。' if ranking
                     else '按输入顺序展示通过一致性检查的活性预测。')
    summary_lines = [lines[0], '', summary_order + description,
                     *lines[5:]]
    summary_answer = '\n'.join(summary_lines)
    for name, label in labels.items():
        summary_answer = summary_answer.replace(name + '：', label + '：')
    lines.extend(["", "来源：trace `" + _cell(trace_id) + "`。"])
    for tool, item in by_tool.items():
        if item:
            lines.append(f"- {tool} [{_cell(item['status'])}]；证据 `{_cell((item.get('quality') or {}).get('evidence_id'))}`。")
    if reused:
        lines.append("仅复用当前聊天紧邻上一轮结构化工具证据，未重新运行科学工具。")
    lines.extend(["", f"所有原始结构化结果（含未参与{operation}的行、阶段错误、靶点及模型来源；未更改预测或阈值）：",
        "```json", json.dumps(observations, ensure_ascii=False, indent=2).replace("`", "\\u0060").replace("<", "\\u003c"), "```"])
    partial = bool(issues or excluded)
    # Keep the source batch intact. A follow-up position refers to the report,
    # where rows omitted from ranking appear separately after the eligible rows.
    displayed = ([_canonical(row['smiles']) for row in eligible] + [smi for smi, _ in excluded]
                 if ranking else list(smiles))
    if matched is not None:
        # Hidden rows have no position. The observation keeps the entire batch.
        displayed = matched
    return {"activity_display_order": displayed,
            "final_answer": "\n".join(lines), "summary_answer": summary_answer, "success": not partial,
            "status": "partial" if partial else "completed", "partial": partial}


def _converted_activity(row, unit, explain):
    value = row.get('predicted_pIC50')
    try:
        exponent = 9 if unit.lower() == 'nm' else 6
        converted = 10 ** (exponent - value) if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        converted = None
    if converted is None or not math.isfinite(converted) or converted <= 0:
        return {'final_answer': '上一轮没有可换算的有效 pIC50 预测值。',
                'status': 'not_calculated', 'success': False}
    review = _exclusion(row)
    note = '；分类与回归不一致或证据不完整，需复核' if review else ''
    unit_name = '微摩尔' if unit == 'μM' else '纳摩尔'
    answer = (f"分子 `{_cell(row['smiles'])}` 对 {_cell(row['requested_target'])} 的预测 pIC50 "
              f"为 {value:.6g}，按 IC50（{unit_name}，{unit}）= 10^({exponent} − pIC50) 换算约为 {converted:.4g} {unit}{note}。"
              '这是由模型预测值换算的浓度，表示预测的半数抑制浓度，不能作为实验测定结果。')
    if explain:
        from src.activity.family_contract import LABEL_THRESHOLD, PROBABILITY_THRESHOLD
        probability = row.get('activity_probability')
        answer += (f" 原始活性概率：{_cell(probability)}；预测分类：{_cell(row.get('activity_class'))}。"
                   if probability is not None else ' 原始活性概率不可用。')
        if (row.get('label_threshold') == LABEL_THRESHOLD
                and row.get('probability_threshold') == PROBABILITY_THRESHOLD):
            answer += (f' 分类概率阈值为 {PROBABILITY_THRESHOLD}，回归 pIC50 的活性标签阈值为 {LABEL_THRESHOLD}。')
            if row.get('classification_regression_consistent') is False:
                answer += '两个模型给出的活性标签不同，具体原因无法由这些结果确定，需复核并以实验验证。'
            elif row.get('classification_regression_consistent') is True:
                answer += '按各自阈值判断，两个模型给出的活性标签一致。'
        else:
            answer += ' 未提供可验证的阈值信息，无法进一步解释一致性。'
    return {'final_answer': answer, 'status': 'partial' if review else 'completed',
            'success': not bool(review)}


def activity_limits(row, fields, class_ref=None):
    """Describe what a verified prediction can establish, without inferring missing measurements."""
    label = row.get('activity_class')
    if ((class_ref and class_ref != label) or row.get('execution_status') != 'passed'
            or (row.get('predicted_pIC50') is None and not label)):
        return {'status': 'not_calculated', 'content': '无法核对所选行的预测或引用的分类，未重新计算。'}
    lines = [f"`{_cell(row['smiles'])}` 对 {_cell(row['requested_target'])} 的模型预测如下。"]
    for key, title in (('activity_class', '分类'), ('activity_probability', '活性概率'), ('predicted_pIC50', 'pIC50')):
        if row.get(key) is not None:
            lines.append(f"{title}为 {_cell(row[key])}。")
    if row.get('classification_regression_consistent') is False:
        lines.append('分类与回归预测不一致，需要复核。')
    if 'species' in fields:
        scope = (row.get('provenance') or {}).get('scope')
        species = scope.get('species') if isinstance(scope, dict) else None
        lines.append({'mixed': '模型范围为混合物种，不能将其视为人源特异预测。',
                      'human': '模型范围标注为人源。'}.get(species, '模型的物种范围未明确为人源。'))
    if 'applicability' in fields:
        lines.append('记录中未提供该结构的适用域评估，无法判断是否在模型适用域内。')
    lines.append('单凭模型预测不能证明存在或不存在实验活性。')
    return {'content': ' '.join(lines),
            'status': 'completed' if fields == ['experimental'] and row.get('status') == 'passed' else 'partial'}


def followup_answer(query, history, session_id):
    """Resolve literal row replies and report evidence gaps without deciding intent."""
    from .activity_evidence_inspection import (
        inspection_answer, literal_activity_selection, requires_activity_evidence, valid_inspection_evidence,
    )
    last = history[-1] if history else {}
    previous = last.get('activity_evidence')
    owned = isinstance(previous, dict) and session_id and previous.get('session_id') == session_id
    order = last.get('activity_display_order', ()) if owned else ()
    inspection = literal_activity_selection(query, last) if order else None
    if inspection is None and not requires_activity_evidence(query):
        return None
    if not owned:
        # Only Pi can distinguish an independent discussion from a missing read.
        return {'unavailable_source': 'activity', 'status': 'not_calculated', 'success': False,
                'final_answer': '缺少本会话可核对的活性证据，未重新计算。请提供原始预测记录。'}

    # Recheck detached data. A corrupt record must never become an ordinary answer.
    evidence = rechecked_activity_evidence(previous, session_id)
    if evidence is None:
        return {'final_answer': '上一轮活性记录未通过完整性复核，无法安全解读原始预测；未重新计算，也未沿用该证据。',
                'status': 'not_calculated', 'success': False}
    if inspection is None:
        if not valid_inspection_evidence(evidence):
            return inspection_answer(evidence, {'selectors': (), 'all': True})
        return {'final_answer': '本次追问包含记录以外的要求，未重新计算。'
                '可查看上一轮的原始活性概率、pIC50、分类、一致性和排除原因；'
                '新增指标或其他靶点没有可对应证据，请拆分请求。',
                'status': 'not_calculated', 'success': False}
    positions = inspection.get('positions', ())
    if any(not 1 <= pos <= len(order) for pos in positions):
        view = {'final_answer': '无法确定要查看本批中的哪一个分子，请指定已列出的序号或 SMILES。',
                'status': 'not_calculated', 'success': False}
        if order and valid_inspection_evidence(evidence):
            view.update(activity_evidence=evidence,
                        activity_position=last.get('activity_position'))
            if inspection.get('brief'):
                view['activity_brief'] = True
        return view
    single_position = len(positions) == 1 and not inspection['selectors'] and not inspection['all']
    inspection['selectors'] += tuple(order[pos - 1] for pos in positions)
    view = inspection_answer(evidence, inspection)
    if inspection.get('brief') and 'activity_evidence' in view and not last.get('activity_conversion'):
        view['activity_brief'] = True
    if single_position and 'activity_evidence' in view:
        view['activity_position'] = positions[0]
        if inspection.get('brief') and last.get('activity_conversion'):
            view['activity_conversion'] = last['activity_conversion']
    return view


def comparison_answer(query, result, session_id, *, reviewed=None):
    tools = tuple(reviewed['tools']) if reviewed else comparison_tools(query)
    if not tools:
        return None
    smiles = _requested_smiles(query)
    observations = _observations(result, tools)
    if not smiles or not _bounded(observations):
        return {"final_answer": "比较未完成：候选超过边界或结构化证据无法安全完整展示，请缩小请求范围。",
                "success": False, "status": "partial", "partial": True}
    evidence = accepted_activity_evidence(result, query, session_id)
    order = reviewed['order'] if reviewed else ('pic50_desc' if ranking_requested(query) else 'input')
    condition = None
    if reviewed and 'filter' in reviewed:
        from src.agent.planning.comparison_request import comparison_literals
        try:
            operands = comparison_literals(query, reviewed, comparison_structures(query))
        except ValueError:
            operands = []
        condition = ActivityFilter.bind(reviewed['filter'], operands)
        if not condition:
            return dict(status='not_calculated', success=False, final_answer='无法核对筛选条件。')
    return _render(smiles, observations, result.get("trace_id"), tools,
                   activity_bound=evidence is not None, condition=condition,
                   ranking=None if order == 'input' else ACTIVITY_RANKINGS[order])
