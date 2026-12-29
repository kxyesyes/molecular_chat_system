"""Opt-in server transport; no routes, model fallback or production activation."""
import asyncio
from html import escape
import inspect
import json
import math
import re
from collections import deque
from contextlib import suppress
from threading import Lock

from src.agent.contracts import AgentResult, AgentExecutionError, AgentErrorCode, RunOutcome, ToolResult, ToolProvenance
from src.agent.scientific_session.decision_bounds import validate_json
from src.agent.persistence.redaction import redact_sensitive, sanitize_bounded
from src.agent.runtime.event_bus import AgentEventBus
from src.agent.runtime.worker_ownership import WorkerCleanupError
from .model_lifecycle import finish_on_cancel
from src.agent.property_constraints import display_descriptor
from src.agent.tools.target_observation import resolution_preview, target_resolution_limit


MAX_PENDING_EVENTS = 128
ADMET_PREVIEW_ENDPOINTS = 8
SEND_TIMEOUT_SECONDS = 30
_DISPLAY_WARNING = '部分显示内容已脱敏或省略，请查阅授权证据记录。'
_TERMINAL_EVENTS = frozenset({'task_completed', 'task_partial', 'task_failed',
                              'task_rejected', 'task_cancelled'})


def _display_cell(value):
    """Keep deterministic scientific cells safe for Markdown table output."""
    if value is None:
        return '不可用'
    return str(value).replace('|', r'\|').replace('`', r'\`').replace('\r', ' ').replace('\n', ' ')


def _display_prediction_value(value):
    """Format numeric prediction cells without changing stored evidence."""
    if isinstance(value, bool):
        return _display_cell(value)
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return _display_cell(format(float(value), '.4g'))
    return _display_cell(value)


def scientific_display_answer(results, *, concise=False, metrics=None):
    """Render verified property observations for people while retaining JSON audit data.

    The decision policy deliberately stores scientific answers as allowlisted JSON.
    This presentation-only projection consumes the already validated tool result,
    never model prose, and returns ``None`` when no supported observation exists.
    """
    rows = []
    evidence_ids = []
    versions = []
    for result in results or ():
        if getattr(result, 'tool_name', None) != 'property_calculator':
            continue
        status = getattr(getattr(result, 'status', None), 'value', None)
        if status not in {'succeeded', 'partial'} or getattr(result, 'error', None) is not None:
            continue
        for row in (getattr(result, 'data', None) or ()):
            if not isinstance(row, dict) or not isinstance(row.get('properties'), dict):
                continue
            props = row['properties']
            rows.append((row.get('smiles'), props))
        quality = getattr(result, 'quality', {}) or {}
        evidence_id = quality.get('evidence_id')
        if isinstance(evidence_id, str) and evidence_id:
            evidence_ids.append(evidence_id)
        provenance = getattr(result, 'provenance', None)
        version = getattr(provenance, 'tool_version', None)
        if isinstance(version, str) and version:
            versions.append(version)
    if not rows:
        return None
    lines = [property_table(rows, metrics)]
    if not concise:
        lines.extend(['', '来源：property_calculator（结构化工具结果）。'])
        if versions:
            lines.append('工具版本：' + ', '.join(dict.fromkeys(versions)) + '。')
        if evidence_ids:
            lines.append('证据 ID：' + '、'.join(dict.fromkeys(evidence_ids)) + '。')
    return '\n'.join(lines)


PROPERTY_COLUMNS = (
    ('formula', '分子式', 'molecular_formula'),
    ('mw', '分子量 (Da)', 'molecular_weight'),
    ('logp', 'logP', 'logp'),
    ('tpsa', 'TPSA (Å²)', 'tpsa'),
    ('hbd', 'HBD', 'hbd'),
    ('hba', 'HBA', 'hba'),
    ('qed', 'QED', 'qed'),
    ('rotatable_bonds', '可旋转键数', 'rotatable_bonds'),
)


def property_table(rows, metrics, *, original_positions=None):
    """Display verified (SMILES, properties) rows in their supplied order."""
    selected = [column for column in PROPERTY_COLUMNS if not metrics or column[0] in metrics]
    lines = [
        '## 分子性质计算结果',
        '',
        ('| 原编号 ' if original_positions else '') + '| SMILES | ' + ' | '.join(column[1] for column in selected) + ' |',
        ('|---:' if original_positions else '') + '|---|' + '|'.join('---' if column[0] == 'formula' else '---:' for column in selected) + '|',
    ]
    for i, (smiles, props) in enumerate(rows):
        structure = f'`{_display_cell(smiles)}`'
        if original_positions:
            structure = f'{original_positions[i]} | {structure}'
        lines.append('| ' + ' | '.join((structure, *(_display_cell(props.get(column[2]))
            for column in selected))) + ' |')
    return '\n'.join(lines)


def _requested_admet_endpoints(query):
    from src.agent.planning.request_parsing import positive_intent_text
    from .scientific_obligations import (admet_column_lists, _BBB_REQUEST, _COLLOQUIAL_BBB, _CYP3A4_INHIBITION,
                                         _CYP3A4_SUBSTRATE, _ADMET_ENDPOINT_PREDICTION,
                                         endpoint_prediction_text)
    from src.agent.contracts.descriptor_request import ADMET_ENDPOINT_ID, ENDPOINT_ALIASES, SOLUBILITY_ENDPOINT
    if not isinstance(query, str):
        return ()
    positive = positive_intent_text(query)
    names = [name for _, _, columns in admet_column_lists(positive) for name in columns
             if name.casefold() not in {'adme', 'admet'}]
    endpoint_query = endpoint_prediction_text(positive)
    for match in _ADMET_ENDPOINT_PREDICTION.finditer(endpoint_query):
        names.extend({'herg': 'hERG', 'dili': 'DILI', 'bbb': 'BBB_Martins'}[name.casefold()]
                     for name in re.findall(r'hERG|DILI|BBB', match.group(), re.I))
    endpoint_name = '(?:' + '|'.join(map(re.escape, ENDPOINT_ALIASES)) + r'|[A-Za-z][A-Za-z0-9_-]{0,63})'
    focused_lists = re.finditer(
        rf'重点(?:列出|查看|关注|给出)\s*(?:各自的)?\s*({endpoint_name}'
        rf'(?:\s*(?:、|，|,|和|与|及|and)\s*{endpoint_name})*)\s*(?=[，,。；;！？!?]|$)', positive, re.I)
    names.extend(ENDPOINT_ALIASES.get(name.casefold(), name) for match in focused_lists
                 for name in re.split(r'\s*(?:、|，|,|和|与|及|\band\b)\s*', match[1], flags=re.I)
                 if name.casefold() not in {'adme', 'admet', 'and'})
    included_lists = re.finditer(
        r'(?:包括|包含)\s*([A-Za-z][A-Za-z0-9_-]{0,63}'
        r'(?:\s*(?:、|和|与|及|and)\s*[A-Za-z][A-Za-z0-9_-]{0,63})*)'
        r'(?=\s*[，,。；;！？!?]|\s*$)', positive, re.I)
    names.extend(name for match in included_lists
                 for name in re.findall(r'[A-Za-z][A-Za-z0-9_-]{0,63}', match.group(1))
                 if name.casefold() not in {'adme', 'admet', 'and'})
    comparisons = re.finditer(
        r'(?:比较|对比)\s*(?:(?:它们|两者|这两个分子|两个分子)的\s*)?'
        r'([A-Za-z][A-Za-z0-9_-]{0,63}(?:\s*(?:、|，|,|和|与|及|and)\s*'
        r'[A-Za-z][A-Za-z0-9_-]{0,63})*)\s*(?:的)?(?:风险|预测值|预测结果)',
        positive, re.I)
    names.extend(name for match in comparisons
                 for name in re.findall(r'[A-Za-z][A-Za-z0-9_-]{0,63}', match.group(1))
                 if name.casefold() not in {'adme', 'admet', 'and'})
    if _BBB_REQUEST.search(positive) or _COLLOQUIAL_BBB.search(positive):
        names.append('BBB_Martins')
    if _CYP3A4_INHIBITION.search(positive):
        names.append('CYP3A4_Veith')
    if _CYP3A4_SUBSTRATE.search(positive):
        names.append('CYP3A4_Substrate_CarbonMangels')
    if SOLUBILITY_ENDPOINT.search(positive):
        names.append('Solubility_AqSolDB')
    if '肝毒性' in positive:
        names.append(ENDPOINT_ALIASES['肝毒性'])
    # Preserve any explicit list order, then account for individual IDs even
    # when the question also contains descriptors or unrelated punctuation.
    known = {name.casefold() for name in names}
    names.extend(ENDPOINT_ALIASES[m[0].casefold()] for m in ADMET_ENDPOINT_ID.finditer(positive)
                 if m[0].casefold() not in known)
    # Direct endpoint lists and prediction phrases may both match. Canonicalize
    # the BBB shorthand before deduplication so it cannot become a missing row.
    return tuple(dict.fromkeys('BBB_Martins' if name.casefold() == 'bbb' else name for name in names))


def focused_admet_table(rows, requested_endpoints, *, details_available):
    """Render named model predictions in subject order and track coverage of every cell."""
    lines = ['## ADMET 预测结果', '',
             '| 端点 | ' + ' | '.join(f"`{_display_cell(row.get('smiles'))}`" for row, _, _ in rows) + ' |',
             '|---|' + '---|' * len(rows)]
    complete = True
    for name in requested_endpoints:
        values = []
        for _, admet, endpoints in rows:
            if not admet:
                complete = False
                values.append('该分子预测失败')
                continue
            endpoint = next((value for key, value in endpoints.items() if key.casefold() == name.casefold()), None)
            if not isinstance(endpoint, dict) or endpoint.get('source') != 'admet_ai_model':
                complete = False
                values.append('未返回可用预测')
            elif endpoint.get('validity') == 'out_of_range':
                complete = False
                values.append('超出物理范围，预测不可用')
            else:
                kind = {'classification': '分类', 'regression': '回归'}.get(endpoint.get('task_type'), '未标明')
                number = endpoint.get('value')
                display_value = _display_prediction_value(number)
                if name.casefold() in {'herg', 'dili'} and endpoint.get('task_type') == 'classification':
                    threshold = admet.get('risk_threshold')
                    if (type(threshold) in (int, float) and math.isfinite(threshold) and 0 <= threshold <= 1
                            and type(number) in (int, float) and math.isfinite(number) and 0 <= number <= 1):
                        hit = number >= threshold
                        if (float(display_value) >= threshold) != hit:
                            display_value = str(number)
                        verdict = ('命中（≥ ' if hit else '未命中（< ') + str(threshold) + '）'
                    else:
                        verdict = '阈值判定未提供'
                    values.append(f'{display_value}；{verdict}')
                else:
                    values.append(f"{display_value} ({_display_cell(endpoint.get('unit'))}, {kind})")
        label = {'Solubility_AqSolDB': '水溶解度',
                 'BBB_Martins': '血脑屏障通透性（分类分数）'}.get(name, name)
        lines.append('| ' + _display_cell(label) + ' | ' + ' | '.join(values) + ' |')
    toxicity_names = [name for name in requested_endpoints if name.casefold() in {'herg', 'dili'}]
    if toxicity_names:
        lines.append('\n' + '、'.join(toxicity_names) + ' 数值为模型分类分数，不是人体发生率；阈值命中仅表示筛查信号。')
    if details_available:
        lines.append('\n其他预测及异常见明细。')
    return '\n'.join(lines), complete


def _admet_display_answer(data, evidence_id=None, *, concise=False, requested_endpoints=(), focused_only=False,
                          include_provenance=True):
    """Render only validated ADMET-AI fields for the Web result card."""
    rows = []
    for row in data or ():
        if not isinstance(row, dict):
            continue
        if row.get('status') in {'failed', 'invalid_input', 'unavailable'}:
            rows.append((row, {}, {}))
            continue
        if row.get('status', 'succeeded') not in {'succeeded', 'passed'}:
            continue
        admet = row.get('admet')
        if not isinstance(admet, dict) or admet.get('prediction_method') != 'admet_ai':
            continue
        endpoints = admet.get('endpoints')
        if not isinstance(endpoints, dict) or not endpoints:
            continue
        rows.append((row, admet, endpoints))
    first = next((admet for _, admet, _ in rows if admet), None)
    if first is None:
        return ''

    if focused_only and concise and requested_endpoints:
        return focused_admet_table(rows, requested_endpoints, details_available=True)[0]

    model_name = _display_cell(first.get('model_name'))
    model_version = _display_cell(first.get('model_version'))
    detailed_sources = include_provenance and not concise
    lines = ['## ADMET-AI 预测结果' if detailed_sources else '## ADMET 预测结果', '']
    if detailed_sources:
        lines.extend([f'模型：{model_name} {model_version}',
                      '结果来自本地 ADMET-AI 模型；模型预测不等于实验结果。'])
    batch_comparison = concise and len(rows) > 1
    if batch_comparison:
        endpoint_ids = list(dict.fromkeys(
            endpoint_id for _, _, endpoints in rows
            for endpoint_id, endpoint in endpoints.items()
            if isinstance(endpoint, dict) and endpoint.get('source') == 'admet_ai_model'
        ))
        requested = {name.casefold() for name in requested_endpoints}
        risk_ids = {endpoint_id for _, admet, _ in rows
                    for endpoint_id in (admet.get('risk_endpoint_ids') or ())}
        endpoint_ids.sort(key=lambda name: (name.casefold() not in requested, name not in risk_ids))
        lines.extend(['', '| 端点 | ' + ' | '.join(f"`{_display_cell(row.get('smiles'))}`" for row, _, _ in rows) + ' |',
                      '|---|' + '---|' * len(rows)])
        for endpoint_id in endpoint_ids[:max(ADMET_PREVIEW_ENDPOINTS, len(requested_endpoints))]:
            values = []
            for _, admet, endpoints in rows:
                if not admet:
                    values.append('该分子预测失败')
                    continue
                endpoint = endpoints.get(endpoint_id)
                if not isinstance(endpoint, dict):
                    values.append('未返回')
                    continue
                if endpoint.get('validity') == 'out_of_range':
                    values.append('超出物理范围，预测不可用')
                    continue
                kind = {'classification': '分类', 'regression': '回归'}.get(endpoint.get('task_type'), '未标明')
                source = '' if endpoint.get('source') == 'admet_ai_model' else ', 非模型端点'
                values.append(f"{_display_prediction_value(endpoint.get('value'))} "
                              f"({_display_cell(endpoint.get('unit'))}, {kind}{source})")
            label = '血脑屏障通透性' if endpoint_id == 'BBB_Martins' and endpoint_id.casefold() in requested else endpoint_id
            lines.append('| ' + _display_cell(label) + ' | ' + ' | '.join(values) + ' |')
        if len(endpoint_ids) > max(ADMET_PREVIEW_ENDPOINTS, len(requested_endpoints)):
            lines.extend(['', '完整端点请展开“查看明细”。'])
    for row, admet, endpoints in rows:
        if not admet:
            lines.append(f"\n分子 `{_display_cell(row.get('smiles'))}` 的 ADMET 预测失败。")
            continue
        lines.extend([
            '',
            f"SMILES：`{_display_cell(row.get('smiles'))}`",
            f"返回端点：{sum(isinstance(endpoint, dict) for endpoint in endpoints.values())}；"
            f"风险筛查分类端点：{_display_cell(admet.get('total_endpoints'))}；"
            f"阈值命中项：{_display_cell(admet.get('risk_count'))}",
        ])
        invalid = [name for name, endpoint in endpoints.items()
                   if isinstance(endpoint, dict) and endpoint.get('validity') == 'out_of_range']
        if invalid:
            lines.append('以下端点的原始模型输出超出物理范围，预测不可用：' + '、'.join(map(_display_cell, invalid)) + '。')
        risk_ids = admet.get('risk_endpoint_ids')
        if isinstance(risk_ids, list) and all(isinstance(value, str) and value for value in risk_ids):
            hit_names = []
            for endpoint_id in risk_ids:
                endpoint = endpoints.get(endpoint_id)
                name = endpoint.get('name') if isinstance(endpoint, dict) else None
                hit_names.append(_display_cell(name or endpoint_id))
            if hit_names:
                lines.append('阈值命中端点：' + '、'.join(hit_names))
            threshold = admet.get('risk_threshold')
            if type(threshold) in (int, float) and math.isfinite(threshold) and 0 <= threshold <= 1:
                lines.append(f'风险分类筛查阈值：{_display_prediction_value(threshold)}')
        elif admet.get('risk_count'):
            lines.append('阈值命中端点：请展开完整端点明细')
        if batch_comparison:
            continue
        endpoint_rows = [(name, endpoint) for name, endpoint in endpoints.items()
                         if isinstance(endpoint, dict)]
        if concise:
            # The backend places calculated RDKit descriptors first. Preview
            # actual model endpoints when present, retaining every original
            # endpoint and its method in the immutable details snapshot.
            predicted_rows = [(name, endpoint) for name, endpoint in endpoint_rows
                              if endpoint.get('source') == 'admet_ai_model']
            endpoint_rows = predicted_rows or endpoint_rows
            requested = {name.casefold() for name in requested_endpoints}
            endpoint_rows.sort(key=lambda item: (item[0].casefold() not in requested,
                                                item[0] not in risk_ids if isinstance(risk_ids, list) else True))
        value_label = '模型预测值' if not detailed_sources and endpoint_rows and all(
            endpoint.get('source') == 'admet_ai_model' for _, endpoint in endpoint_rows) else '数值'
        lines.extend([
            '',
            '| 端点 | 预测值 | 单位 | 类别 | 来源 |' if detailed_sources else f'| 端点 | {value_label} | 单位 | 类型 |',
            '|---|---:|---|---|---|' if detailed_sources else '|---|---:|---|---|',
        ])
        shown = 0
        for endpoint_id, endpoint in endpoint_rows:
            if concise and shown == max(ADMET_PREVIEW_ENDPOINTS, len(requested_endpoints)):
                break
            label = ('血脑屏障通透性' if concise and endpoint_id == 'BBB_Martins'
                     and endpoint_id.casefold() in requested else endpoint_id)
            value = ('超出物理范围，预测不可用' if endpoint.get('validity') == 'out_of_range'
                     else _display_prediction_value(endpoint.get('value')))
            values = (label, value, endpoint.get('unit'))
            if detailed_sources:
                values += (endpoint.get('category'), endpoint.get('source'))
            else:
                kind = {'classification': '分类', 'regression': '回归'}.get(endpoint.get('task_type'), '未标明')
                if not concise and endpoint.get('source') != 'admet_ai_model':
                    kind = '非模型端点'
                values += (kind,)
            lines.append('| ' + ' | '.join(
                value if index == 1 else _display_cell(value)
                for index, value in enumerate(values)
            ) + ' |')
            shown += 1
        if concise and sum(isinstance(endpoint, dict) for endpoint in endpoints.values()) > shown:
            lines.extend(['', '完整端点请展开“查看明细”。'])
    if ('bbb_martins' in {name.casefold() for name in requested_endpoints}
            and any(isinstance(endpoints.get('BBB_Martins'), dict)
                    and endpoints['BBB_Martins'].get('source') == 'admet_ai_model'
                    and endpoints['BBB_Martins'].get('task_type') == 'classification'
                    for _, _, endpoints in rows)):
        lines.extend(['', '血脑屏障通透性数值是模型分类分数，不是实测通透率。'])
    if evidence_id and detailed_sources:
        lines.extend(['', f'证据 ID：{_display_cell(evidence_id)}。'])
    if not concise:
        lines.append('风险汇总是筛查启发式，不是安全性结论；端点需要结合研究目标和实验验证解释。')
    return '\n'.join(lines)


def activity_display_rows(data):
    """Keep only activity rows that appear in the user-facing result."""
    rows = []
    for row in data or ():
        if not isinstance(row, dict):
            continue
        status = row.get('status', 'succeeded')
        execution_status = row.get('execution_status', status)
        if status not in {'succeeded', 'passed', 'partial'} or execution_status == 'failed':
            continue
        if not any(row.get(key) is not None for key in (
                'predicted_pIC50', 'activity_probability', 'value', 'probability')):
            continue
        rows.append(row)
    return rows


def _activity_display_answer(data, *, concise=False):
    """Render allowlisted activity observations for the result summary."""
    rows = activity_display_rows(data)
    if not rows:
        return ''
    lines = ['## 活性预测结果', '']
    for row in rows:
        lines.append(f"SMILES：{_display_cell(row.get('smiles'))}")
        target = row.get('requested_target') or row.get('target')
        if target is not None:
            lines.append(f"靶点：{_display_cell(target)}")
        provenance = row.get('provenance')
        scope = provenance.get('scope') if isinstance(provenance, dict) else None
        species = scope.get('species') if isinstance(scope, dict) else None
        species_name = {'mixed': '混合物种', 'human': '人源', 'mouse': '小鼠',
                        'rat': '大鼠', 'dog': '犬', 'pig': '猪'}.get(species, '未标明') if isinstance(species, str) else '未标明'
        lines.append(f'模型物种范围：{species_name}' + ('；不能视为人源特异预测。' if species == 'mixed' else '。'))
        if row.get('predicted_pIC50') is not None:
            lines.append(f"预测 pIC50：{_display_prediction_value(row.get('predicted_pIC50'))}")
        elif row.get('family_id') and row.get('execution_status') == 'partial':
            lines.append('缺少回归阶段的 pIC50 预测值。')
        if row.get('activity_probability') is not None:
            lines.append(f"活性概率：{_display_prediction_value(row.get('activity_probability'))}")
        if row.get('activity_class') is not None:
            lines.append(f"预测分类：{_display_cell(row.get('activity_class'))}")
        if row.get('label_threshold') is not None:
            lines.append(f"pIC50 分类阈值：{_display_prediction_value(row.get('label_threshold'))}")
        if row.get('probability_threshold') is not None:
            lines.append(f"概率分类阈值：{_display_prediction_value(row.get('probability_threshold'))}")
        if row.get('classification_regression_consistent') is not None:
            state = '一致' if row.get('classification_regression_consistent') else '不一致'
            lines.append(f"分类与回归结果：{state}")
            if not row.get('classification_regression_consistent'):
                lines.append('状态：需复核（已保留分类与回归两项原始预测）')
        lines.append('')
    if not concise:
        lines.append('活性预测用于研究优先级，不等同于实验活性或疗效结论。')
    return '\n'.join(lines).rstrip()


def _target_display_answer(data, evidence_id=None, *, concise=False, experimental_only=False, include_function=True,
                           resolution_limit=None, accession_functions=()):
    """Render the bounded target lookup rows without exposing audit JSON."""
    if not isinstance(data, list):
        return ''

    def availability(value):
        if value is True:
            return '是'
        if value is False:
            return '否'
        return '未知'

    rows = [row for row in data[:20] if isinstance(row, dict)]
    if not rows and not accession_functions:
        return ''

    lines = [
        '## 靶点数据库检索结果',
        '',
        '| 靶点 | 蛋白名称 | 物种 | UniProt | 结构记录数 | 实验结构 | AlphaFold |',
        '|---|---|---|---|---:|---|---|',
    ]
    if not rows:
        lines = lines[:1]
    for row in rows:
        structure_status = row.get('structure_evidence_status')
        structure_count = (
            '未知' if structure_status == 'unavailable'
            else row.get('structure_count', '未知')
        )
        lines.append('| ' + ' | '.join(_display_cell(value) for value in (
            row.get('gene_symbol', row.get('target_name', '不可用')),
            row.get('protein_name', '不可用'),
            row.get('organism', '不可用'),
            row.get('uniprot_id', '不可用'),
            structure_count,
            '未知' if structure_status == 'unavailable' else availability(
                row.get('has_experimental_structure')
            ),
            '未知' if structure_status == 'unavailable' else availability(
                row.get('has_alphafold_structure')
            ),
        )) + ' |')

    def annotation(row):
        return escape(re.sub(r'\s*\(PubMed:\d+(?:,\s*PubMed:\d+)*\)', '', row['function'].strip()))

    if accession_functions:
        from src.agent.target_structure_followup import FUNCTION_LOOKUP_LIMITATIONS
        by_accession = {row['uniprot_id']: row for row in rows}
        functions = []
        for item in accession_functions:
            accession = item['accession']
            row = by_accession.get(accession)
            if item['status'] == 'annotated' and row and row.get('function'):
                gene = _display_cell(row.get('gene_symbol', '靶点'))
                functions.extend(['', f'**{_display_cell(accession)}（{gene}）功能**', '', annotation(row)])
            else:
                detail = FUNCTION_LOOKUP_LIMITATIONS.get(item['status'], '本次未取得可展示的功能注释')
                functions.extend(['', f'{_display_cell(accession)}：{detail}。'])
        lines[1:1] = functions
    elif include_function:
        for row in rows:
            if isinstance(row.get('function'), str) and row['function'].strip():
                target = _display_cell(row.get('gene_symbol', row.get('target_name', '靶点')))
                lines.extend(['', f'**{target} 功能**', '', annotation(row)])

    for row in rows:
        structures = row.get('recommended_structures')
        if not isinstance(structures, list):
            structures = []
        if not structures and not experimental_only and resolution_limit is None:
            if accession_functions and row.get('structure_evidence_status') == 'unavailable':
                lines.extend(['', f"{_display_cell(row['uniprot_id'])} 的实验结构查询暂时不可用。"])
            continue
        target = _display_cell(row.get('gene_symbol', row.get('target_name', '靶点')))
        lines.extend(['', f'**{target} 检索到的结构记录**'])
        if resolution_limit is not None:
            searched = row.get('searched_structure_count', len(structures))
            structures, comparable = resolution_preview(structures, resolution_limit)
            comparable = row.get('comparable_structure_count', comparable)
            lines.append(f'本次检索 {searched} 条结构记录，其中 {comparable} 条实验结构有可比较的分辨率。'
                         f'按分辨率数值从小到大列出 {len(structures)} 条，无法确认全库分辨率最高的结构。')
            if resolution_limit > 20:
                lines.append('单次最多展示 20 条结构。')
        elif experimental_only:
            structures = [structure for structure in structures if isinstance(structure, dict)
                          and structure.get('structure_type') == 'experimental']
            if not structures:
                if accession_functions and row.get('structure_evidence_status') == 'unavailable':
                    lines.append(f"{_display_cell(row['uniprot_id'])} 的实验结构查询暂时不可用。")
                else:
                    lines.append('已返回的记录中未返回实验结构记录。')
                continue
        for structure in structures[:20]:
            if not isinstance(structure, dict):
                continue
            structure_id = _display_cell(structure.get('structure_id'))
            source = _display_cell(structure.get('source'))
            resolution = structure.get('resolution')
            resolution_text = (f'{resolution:g} Å' if type(resolution) in (int, float)
                               and math.isfinite(resolution) and resolution > 0 else '未记录')
            structure_type = {'experimental': '实验结构', 'predicted': '预测结构',
                              'alphafold': '预测结构'}.get(structure.get('structure_type'), '结构类型未标明')
            method = structure.get('method')
            method_text = method.strip() if isinstance(method, str) and method.strip() not in {'', '-'} else '未记录'
            method_display = f'解析方法：{_display_cell(method_text)}；' if structure.get('structure_type') == 'experimental' else ''
            ligand_ids = structure.get('ligand_ids')
            if isinstance(ligand_ids, list) and all(isinstance(value, str) for value in ligand_ids):
                ligand_text = ', '.join(ligand_ids) if ligand_ids else '无记录'
            else:
                ligand_text = '不可用'
            lines.append(
                f'- 结构 ID：{structure_id}；' + ('' if concise else f'来源：{source}；')
                + f'{structure_type}；{method_display}分辨率：{resolution_text}；'
                f'配体 ID：{_display_cell(ligand_text)}。'
            )
        count = row.get('structure_count')
        if resolution_limit is None:
            if experimental_only:
                lines.append('结构记录总数包括其他类型；此处仅展示已返回的实验结构。')
            elif type(count) is int and count > len(structures[:20]):
                lines.append(f'当前展示 {len(structures[:20])} 条，记录总数为 {count}；结构列表未完整展示。')
        if any(isinstance(structure, dict) and structure.get('cache_status') == 'unverified'
               for structure in structures[:20]):
            lines.append('本地结构记录尚未核验；用于对接前，请按靶点和 PDB 编号重新查询结构。')
        lines.append('配体角色和对接口袋尚未核实，不能仅凭配体记录确认结构适合对接。')

    return '\n'.join(lines)


def _compiled_display_observations(result):
    """Read accepted compiled property/ADMET observations without inventing an audit.

    Compiled workflows retain ordinary tool prose rather than the Pi cited-answer
    JSON. This presentation-only adapter uses their existing validated records;
    it never rewrites the result, evidence ledger, or execution authority.
    """
    metadata = result.metadata
    required = metadata.get('required_tools')
    allowed = {'property_calculator', 'drug_likeness_assessment', 'admet_predictor'}
    if (metadata.get('scientific_plan_status') != 'ready'
            or type(required) is not list or not required
            or any(type(name) is not str or name not in allowed for name in required)
            or not ((metadata.get('workflow_version') in {'web-admet-v1', 'web-admet-batch-v1', 'web-property-admet-batch-v1'} and 'admet_predictor' in required)
                    or (metadata.get('workflow_version') in {'web-property-v1', 'web-property-batch-v1'}
                        and ('drug_likeness_assessment' in required or result.partial)
                        and 'admet_predictor' not in required))
            or any(type(item) is not ToolResult or item.tool_name not in required
                   for item in result.tool_results)):
        return None
    from src.agent.validators.partial_observations import verified_mixed_admet
    plan = metadata.get('scientific_plan')
    expected = plan.get('smiles') if isinstance(plan, dict) else None
    blocks = []
    for item in result.tool_results:
        provenance = item.provenance
        if (type(item.quality.get('evidence_id')) is not str or not item.quality['evidence_id']
                or type(provenance) is not ToolProvenance
                or provenance.tool_name != item.tool_name or not provenance.input_digest
                or provenance.demo_mode or provenance.fallback_used):
            continue
        accepted = (item.status.value in {'succeeded', 'partial'} and item.success
                    and item.error is None and item.quality.get('validated') is True)
        if not accepted and not verified_mixed_admet(item, expected):
            continue
        blocks.append({'tool': item.tool_name, 'data': item.data,
                       'status': item.status.value, 'evidence_id': item.quality['evidence_id']})
    return blocks or None


def _bound_activity_display_observations(result):
    """Project a validated Web activity observation when no cited answer exists."""
    if result.metadata.get('binding_profile') != 'medchat-web-v1':
        return None
    required_tools = result.metadata.get('required_tools')
    if isinstance(required_tools, list) and 'activity_predictor' not in required_tools:
        return None
    blocks = []
    for item in result.tool_results:
        if (item.tool_name != 'activity_predictor' or item.status.value not in {'succeeded', 'partial'}
                or item.error is not None or item.quality.get('validated') is not True
                or not isinstance(item.quality.get('evidence_id'), str)
                or not item.quality['evidence_id'] or item.provenance is None
                or item.provenance.demo_mode or item.provenance.fallback_used):
            continue
        proof = item.quality.get('binding_proof')
        if not isinstance(proof, dict) or proof.get('profile') != 'medchat-web-v1':
            continue
        blocks.append({'tool': item.tool_name, 'data': item.data,
                       'status': item.status.value, 'evidence_id': item.quality['evidence_id']})
    return blocks or None


def _retrieval_table(result, block, audit):
    """Only project cited hits that match this turn's original tool rows in order."""
    if (block.get('status') != 'succeeded' or block.get('scientific_usable') is not True
            or block.get('error') is not None):
        return ''
    cited = audit.get('cited_closure_ids')
    key = block.get('evidence_id')
    if (audit.get('citation_checked') is not True or type(cited) is not list
            or type(key) is not str or not key or key not in cited):
        return ''
    matches = [item for item in result.tool_results if item.tool_name == 'rag_search'
               and item.quality.get('evidence_id') == key and item.status.value == 'succeeded']
    if len(matches) != 1 or type(matches[0].data) is not list:
        return ''
    return retrieval_rows(matches[0].data, block['data'])


def retrieval_rows(hits, rows):
    """Format a verified projection, preserving source indices and literal record names."""
    if len(hits) != len(rows):
        return ''
    named = any(isinstance(row, dict) and 'Name' in row for row in rows)
    lines = ['## 本地检索结果', '']
    if named:
        lines.extend(['| SMILES | 检索分数 | 库记录名称 |', '|---|---:|---|'])
    else:
        lines.extend(['| SMILES | 检索分数 |', '|---|---:|'])
    for hit, shown in zip(hits, rows, strict=True):
        if (type(hit) is not dict or type(shown) is not dict
                or any(hit.get(k) != shown.get(k) for k in ('source_index', 'SMILES', 'similarity_score'))):
            return ''
        smiles, score = hit.get('SMILES'), hit.get('similarity_score')
        if (type(smiles) is not str or not smiles.strip() or not smiles.isprintable()
                or '`' in smiles or type(score) not in (float, int) or not math.isfinite(score)):
            return ''
        line = f'| `{_display_cell(smiles)}` | {score} |'
        if named:
            label = '未提供'
            if 'Name' in shown:
                name = shown['Name']
                if type(name) is not str or name != hit.get('Name'):
                    return ''
                # Names are external data. Keep each one in a single literal cell.
                text = escape(' '.join(name.splitlines()))
                label = ''.join(f'&#{ord(c)};' if c in '|`*_[\\]' else c for c in text)
            line += f' {label} |'
        lines.append(line)
    return '\n'.join(lines)


def web_display_observations(result, *, concise=False, _acceptance=None):
    """Read the structured observations eligible for display on this turn."""
    if (result.metadata.get('binding_profile') != 'medchat-web-v1'
            or result.metadata.get('waiting_for_input')
            or result.outcome.value not in {'completed', 'partial'}):
        return None
    try:
        payload = json.loads(result.final_answer)
    except (TypeError, ValueError, RecursionError):
        payload = None
    if (type(payload) is dict and type(payload.get('acceptance')) is dict
            and payload['acceptance'].get('profile') == 'medchat-web-v1'
            and type(payload.get('observations')) is list):
        observations = payload['observations']
        if _acceptance is not None:
            _acceptance.update(payload['acceptance'])
    else:
        # The default/legacy rendering contract stays unchanged.
        observations = _compiled_display_observations(result) if concise else None
        if observations is None:
            observations = _bound_activity_display_observations(result)
    return observations


def web_scientific_display(result, *, concise=False, requested_admet_endpoints=(), experimental_only=False,
                           focused_admet_only=False, include_target_function=True):
    """Project cited answers or reviewed compiled records, never raw tool prose."""
    audit = {}
    observations = web_display_observations(result, concise=concise, _acceptance=audit)
    if observations is None:
        return None
    from types import SimpleNamespace
    requirements = result.metadata.get('task_requirements') or {}
    request = requirements.get('request') or {}
    # Reuse the fields bound before dispatch, including on a resumed card.
    metrics = (request.get('metadata') or {}).get('reviewed_card_metrics')
    if metrics is not None:
        concise = True
    elif concise:
        if (result.metadata.get('workflow_version') in {'web-admet-v1', 'web-property-batch-v1', 'web-property-admet-batch-v1'}
                and 'property_calculator' in result.metadata.get('required_tools', [])):
            metrics = result.metadata.get('metrics')
        query = request.get('query')
        if metrics is None and isinstance(query, str):
            from .scientific_obligations import requested_descriptor_metrics
            metrics = requested_descriptor_metrics(query)
    lines = []
    for block in observations:
        name, data = block['tool'], block.get('data')
        if name == 'property_calculator' and data:
            view = SimpleNamespace(tool_name=name, data=data, error=None,
                status=SimpleNamespace(value=block['status']),
                quality={'evidence_id': block['evidence_id']}, provenance=None)
            lines.append(scientific_display_answer([view], concise=concise, metrics=metrics) or '')
        elif name == 'drug_likeness_assessment' and data:
            if concise and result.metadata.get('workflow_version') == 'web-property-batch-v1':
                section = ['## Lipinski 五规则', '',
                           '| SMILES | 分子量 (Da) | logP | HBA | HBD | 规则判断 |',
                           '|---|---:|---:|---:|---:|---|']
                for row in data:
                    assessment = row['assessment']
                    properties = assessment['molecular_properties']
                    rules = assessment['lipinski_rule_of_five']
                    verdict = '符合' if rules['compliance'] else '不符合'
                    section.append('| ' + ' | '.join(_display_cell(value) for value in (
                        row['smiles'], properties['molecular_weight'], properties['logp'],
                        properties['hba'], properties['hbd'],
                        f"{verdict}（违反 {rules['violation_count']} 项，允许至多 1 项）")) + ' |')
                section.append('规则筛选不能证明口服生物利用度或疗效。')
                lines.append('\n'.join(section))
                continue
            lines.append('## 类药性评估结果')
            for row in data:
                assessment = row['assessment']
                lines.append('SMILES: ' + _display_cell(row['smiles']))
                lines.append('QED评分: ' + _display_cell(assessment.get('qed_score')))
                lipinski = assessment.get('lipinski_rule_of_five', {})
                if (isinstance(lipinski, dict) and type(lipinski.get('violation_count')) is int
                        and type(lipinski.get('compliance')) is bool):
                    verdict = '符合' if lipinski['compliance'] else '不符合'
                    lines.append(f"Lipinski 五规则：{verdict}本工具判定，违反 {lipinski['violation_count']} 项（允许至多 1 项）。")
                    labels = {'molecular_weight': '分子量', 'logp': 'logP', 'hba': 'HBA', 'hbd': 'HBD'}
                    violations = [labels[key] for key in lipinski.get('violations', []) if key in labels]
                    if violations:
                        lines.append('超限指标：' + '、'.join(violations) + '。')
                    properties = assessment.get('molecular_properties', {})
                    if isinstance(properties, dict):
                        fields = (('分子量 (Da)', 'molecular_weight'), ('logP', 'logp'),
                                  ('HBA', 'hba'), ('HBD', 'hbd'))
                        values = [(label, properties.get(key)) for label, key in fields]
                        if all(type(value) in (int, float) and math.isfinite(value) for _, value in values):
                            lines.append('规则依据：' + '；'.join(f'{label} {_display_cell(value)}' for label, value in values) + '。')
                score = assessment.get('overall_assessment', {}).get('score')
                if score is not None:
                    lines.append('规则综合评分: ' + _display_cell(score))
            if not concise:
                lines.append('本结果来自 RDKit 描述符计算与启发式规则判断；综合评分为既有加权规则评分，'
                             '不是成药成功概率，不能确定口服生物利用度或疗效。')
        elif concise and name == 'rag_search' and type(data) is list and data:
            lines.append(_retrieval_table(result, block, audit))
        elif name == 'admet_predictor' and data:
            lines.append(_admet_display_answer(data, block.get('evidence_id'), concise=concise,
                                               requested_endpoints=requested_admet_endpoints,
                                               focused_only=focused_admet_only))
        elif name == 'activity_predictor' and data:
            lines.append(_activity_display_answer(data, concise=concise))
        elif (name == 'lead_optimization_verifier' and block.get('status') == 'succeeded'
              and isinstance(data, dict)
              and (block.get('scientific_usable') is not False
                   or (block.get('reason_codes') == ['optimization_goal_not_supported']
                       and data.get('status') == 'evaluated_not_improved'))):
            candidates = data.get('candidates', [])
            section = ['## 优化目标检查', '',
                       f"基线结构：`{_display_cell(data.get('baseline_smiles'))}`", '',
                       '| 候选 SMILES | 指标 | 基线 | 候选 | 检查结果 |', '|---|---|---:|---:|---|']
            rounded_tie = False
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                comparisons = candidate.get('comparisons') or []
                for comparison in comparisons:
                    metric = comparison.get('metric')
                    baseline, value = comparison.get('baseline_value'), comparison.get('candidate_value')
                    if (not isinstance(metric, str) or type(baseline) not in (int, float)
                            or type(value) not in (int, float) or not math.isfinite(baseline)
                            or not math.isfinite(value) or type(comparison.get('satisfied')) is not bool):
                        continue
                    status = '满足比较目标' if comparison['satisfied'] else '未满足比较目标'
                    if candidate.get('status') == 'unverified':
                        status += '；其他要求未验证'
                    baseline_shown = display_descriptor(metric, baseline)
                    value_shown = display_descriptor(metric, value)
                    if baseline_shown == value_shown and baseline != value:
                        rounded_tie = True
                    label = 'logP' if metric == 'logp' else metric
                    if metric == 'solubility' and comparison.get('units') in ('log(mol/L)', 'mg/mL'):
                        label = f"水溶解度预测（{comparison['units']}）"
                    section.append('| ' + ' | '.join(_display_cell(item) for item in (
                        candidate.get('smiles'), label,
                        baseline_shown, value_shown, status)) + ' |')
                if not comparisons:
                    section.append(f"| {_display_cell(candidate.get('smiles'))} | 未验证 | — | — | 缺少可比较的证据 |")
            if rounded_tie:
                section.append('基线与候选的显示值舍入后相同，比较采用未舍入的计算值。')
            section.append('比较基于计算或预测结果，不代表实验验证。')
            lines.append('\n'.join(section))
        elif name == 'candidate_ranker' and any(reason in block.get('reason_codes', []) for reason in
                ('ranking_evidence_mismatch', 'ranking_candidate_mismatch', 'invalid_scientific_observation',
                 'required_ranking_evidence_missing', 'ranking_count_mismatch')):
            lines.append('候选排序结果未通过校验，未展示排名。')
        elif name == 'candidate_ranker' and isinstance(data, dict):
            rows = data.get('top_candidates', [])
            if rows:
                evidence = [row.get('ranking_evidence', {}) for row in rows]
                if all(e.get('weights_used') == {'properties': .5, 'admet': .25, 'activity': .25}
                       for e in evidence):
                    section = ['## 候选排序', '',
                               '| 排名 | SMILES | 性质（50%） | ADMET（25%） | 活性（25%） | 优先级分数 |',
                               '|---:|---|---:|---:|---:|---:|']
                    for row, scores in zip(rows, evidence):
                        values = (row['rank'], row['canonical_smiles'], scores['property_score'],
                                  scores['admet_score'], scores['activity_score'], row['score'])
                        section.append('| ' + ' | '.join(map(_display_cell, values)) + ' |')
                    lines.insert(0, '\n'.join(section))
                    continue
                section = ['## 候选排序', '', '| 排名 | SMILES | 优先级分数 |', '|---:|---|---:|']
                for row in rows:
                    section.append('| ' + ' | '.join(_display_cell(row.get(key)) for key in
                        ('rank', 'canonical_smiles', 'score')) + ' |')
                if all(e.get('weights_used') == {'properties': .5, 'admet': None, 'activity': None}
                       and e.get('admet_score') is None and e.get('activity_score') is None for e in evidence):
                    section.append('排序依据：0.5 ×（0.7 × QED + 0.3 × LogP 区间评分）；仅使用分子性质。')
                lines.append('\n'.join(section))
        elif name == 'target_database_search' and (data or block.get('accession_functions')):
            query = result.metadata.get('task_requirements', {}).get('request', {}).get('query', '')
            lines.append(_target_display_answer(data, block.get('evidence_id'), concise=concise,
                                                experimental_only=experimental_only,
                                                include_function=include_target_function,
                                                resolution_limit=target_resolution_limit(query),
                                                accession_functions=block.get('accession_functions', ())))
        elif (name == 'target_database_search' and (data is None or data == [])
              and block.get('lookup_status') == 'not_found'
              and block.get('status') == 'succeeded'
              and block.get('scientific_usable') is True and block.get('error') is None):
            lines.append('## 靶点数据库检索结果\n\n本次已查询来源中未找到匹配靶点。'
                         '请核对名称、物种或 UniProt accession。')
    return '\n\n'.join(line for line in lines if line)


class _DeliveryError(Exception):
    """Only fixed internal reason codes, never provider diagnostics."""


class _EventBuffer:
    """Bound both retained frames and cross-thread event-loop notifications."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.lock = Lock()
        self.frames = deque()
        self.notified = False
        self.finished = False
        self.closed = False
        self.error = None

    def _notify(self):
        # Called under lock. The consumer resets this only once fully drained.
        if not self.notified:
            self.notified = True
            self.loop.call_soon_threadsafe(self.ready.set)

    def publish(self, prepare):
        with self.lock:
            if self.closed or self.error or self.finished:
                return
            if len(self.frames) >= MAX_PENDING_EVENTS:
                self.error = 'event_buffer_overflow'
            else:
                try:
                    self.frames.append(prepare())
                except Exception:
                    self.error = 'event_display_invalid'
            self._notify()

    def finish(self):
        with self.lock:
            if not self.closed:
                self.finished = True
                self._notify()

    def close(self):
        with self.lock:
            self.closed = True
            self.frames.clear()

    async def get(self):
        while True:
            with self.lock:
                if self.error:
                    raise _DeliveryError(self.error)
                if self.frames:
                    return self.frames.popleft()
                if self.finished:
                    return None
                self.ready.clear()
                self.notified = False
            await self.ready.wait()


def _failure(context, reason):
    return AgentResult(context.trace_id, False, '代理执行或结果传输未完成，请检查模型或服务状态。',
        error=AgentExecutionError(AgentErrorCode.INTERNAL_ERROR, 'Isolated agent request failed'),
        outcome=RunOutcome.FAILED, metadata={'stop_reason': reason})


def _public_admission(value):
    """Bounded presentation only; durable Session metadata retains its binding."""
    validate_json(value, max_bytes=16384, reason='result_display_invalid')
    public = {key: value[key] for key in (
        'version', 'intent_requests', 'total_model_requests', 'stage', 'reason') if key in value}
    record = value.get('intent_record')
    if type(record) is dict:
        public['intent_record'] = {key: record[key] for key in (
            'intent_id', 'trace_id', 'turn_id', 'request_id', 'phase', 'protocol_name',
            'protocol_version', 'stage', 'stages', 'http_status', 'parser_outcome',
            'completion', 'model_call_metadata') if key in record}
    return public


def _presentation_admission(value):
    # Only the reserved result metadata field, never similarly named tool data.
    metadata = value.get('metadata') if type(value) is dict else None
    if type(metadata) is dict and 'ordinary_admission' in metadata:
        return {**value, 'metadata': {**metadata,
            'ordinary_admission': _public_admission(metadata['ordinary_admission'])}}
    return value


def _durable_admission_facts(store, trace_id, carry):
    """Recover only committed call facts after settlement, never resume authority."""
    try:
        saved = store.get_run(trace_id)['metadata']
        ordinary = saved['ordinary_admission']
        if ordinary['binding'] != carry.binding():
            raise ValueError('different admission')
        counters = {key: saved['decision_loop'][key] for key in (
            'model_requests', 'intent_requests', 'total_model_requests', 'model_calls',
            'protocol_repairs', 'tool_budget_reserved', 'reused_decisions')}
        validate_json(counters, max_bytes=64 * 1024, reason='result_display_invalid')
        validate_json(ordinary, max_bytes=16384, reason='result_display_invalid')
        return {**counters, 'ordinary_admission': ordinary}
    except Exception:
        return {}  # Unavailable durable facts must not be reconstructed.


def _event_frame(handler, event, result_format=None):
    raw = event.to_dict()
    compacted = False
    if (raw.get('event') == 'tool_completed' and raw.get('tool') == 'activity_predictor'
            and type(raw.get('payload')) is dict):
        payload = raw['payload']
        raw['payload'] = {key: payload[key] for key in ('success', 'status', 'round', 'decision_id') if key in payload}
        raw['message'] = '活性预测已运行，结果正在校验。'
        compacted = True
    elif (result_format == 'summary_details_v1' and raw['event'] in {'tool_completed', 'tool_failed'}
            and isinstance(raw['payload'], dict)):
        # Full observations are delivered once in the authenticated result details.
        payload = raw['payload']
        status = {key: payload[key] for key in ('success', 'status', 'round', 'decision_id') if key in payload}
        error = payload.get('error')
        if isinstance(error, dict):
            status['error'] = {key: error[key] for key in ('code', 'message') if key in error}
            if isinstance(error.get('details'), dict):
                status['error']['details'] = {key: error['details'][key] for key in ('reason', 'stage', 'executed')
                                              if key in error['details']}
        if isinstance(payload.get('quality'), dict):
            status['quality'] = {key: payload['quality'][key] for key in ('reason', 'executed', 'invocation_may_still_be_running')
                                 if key in payload['quality']}
        raw['payload'] = status
        compacted = True
    if raw['event'] in _TERMINAL_EVENTS and type(raw['payload']) is dict:
        payload = raw['payload']
        if 'tool_result_sequence' in payload:
            # Terminal events repeat the whole aggregate (including three tool
            # result indexes). Its full content is sent once as agent_result.
            validate_json(raw, max_bytes=4 * 1024 * 1024, max_nodes=65536,
                          reason='event_display_invalid')
            raw['payload'] = {key: payload.get(key) for key in ('success', 'status', 'partial')}
            raw['payload']['result_delivery'] = 'agent_result'
            compacted = True
    validate_json(raw, max_bytes=64 * 1024, reason='event_display_invalid')
    raw['payload'] = _presentation_admission(raw['payload'])
    public = handler._sanitize_agent_event(raw)
    changed = compacted or public != raw
    return json.dumps({'type': 'agent_event', 'event': public,
                       'display_redacted_or_truncated': changed}, ensure_ascii=False, allow_nan=False), changed


def _result_frame(handler, result, display_changed, *, business_view=None,
                  result_format=None, details_reference=None, details_error=None):
    if result_format == 'summary_details_v1':
        from .result_summary import summary_frames
        return summary_frames(handler, result, business_view=business_view,
                              details_reference=details_reference, details_error=details_error)
    if (type(result) is not AgentResult or type(result.metadata) is not dict
            or type(result.warnings) is not list or type(result.success) is not bool):
        raise _DeliveryError('result_display_invalid')
    envelope = result.to_legacy_dict()
    from .result_details_projection import (accepted_ranking_ids, hide_unaccepted_ranking,
                                            scrub_unaccepted_ranking_failure, scrub_run_error,
                                            species_mismatch_ids, hide_species_mismatch)
    accepted = accepted_ranking_ids(result)
    if accepted is not None:
        rejected_aggregate = {'evidence': [], 'artifacts': []}
        for value in envelope.get('tool_result_sequence', []):
            quality = value.get('quality') if isinstance(value, dict) else None
            unaccepted = (value.get('tool_name') == 'candidate_ranker' and
                          (not isinstance(quality, dict) or quality.get('evidence_id') not in accepted))
            for key in rejected_aggregate:
                if unaccepted and isinstance(value.get(key), list):
                    rejected_aggregate[key].extend(value[key])
        def filter_ranking(value, name):
            if (name == 'candidate_ranker' and isinstance(value, dict)
                    and (not isinstance(value.get('quality'), dict)
                         or value['quality'].get('evidence_id') not in accepted)):
                if value.get('data') is not None or value.get('success') is True:
                    hide_unaccepted_ranking(value)
                else:
                    scrub_unaccepted_ranking_failure(value)
        for value in envelope.get('tool_result_sequence', []):
            filter_ranking(value, value.get('tool_name'))
        for value in envelope.get('tool_results_by_step', {}).values():
            filter_ranking(value, value.get('tool_name'))
        for name, value in envelope.get('tool_results', {}).items():
            filter_ranking(value, name)
        for key in rejected_aggregate:
            if isinstance(envelope.get(key), list):
                envelope[key] = [item for item in envelope[key]
                    if item not in rejected_aggregate[key]]
        envelope['error'] = scrub_run_error(result, envelope.get('error'))
    species_rejected = species_mismatch_ids(result)
    if species_rejected:
        discarded = {'evidence': [], 'artifacts': []}
        for value in envelope.get('tool_result_sequence', []):
            if (value.get('tool_name') == 'activity_predictor'
                    and value.get('quality', {}).get('evidence_id') in species_rejected):
                for key in discarded:
                    discarded[key].extend(value.get(key) or [])
                hide_species_mismatch(value)
        for value in envelope.get('tool_results_by_step', {}).values():
            if (value.get('tool_name') == 'activity_predictor'
                    and value.get('quality', {}).get('evidence_id') in species_rejected):
                hide_species_mismatch(value)
        for name, value in envelope.get('tool_results', {}).items():
            if name == 'activity_predictor' and value.get('quality', {}).get('evidence_id') in species_rejected:
                hide_species_mismatch(value)
        for key in discarded:
            if isinstance(envelope.get(key), list):
                envelope[key] = [item for item in envelope[key] if item not in discarded[key]]
    envelope.update(type='agent_result', trace_id=result.trace_id,
                    final_answer=result.final_answer or result.message)
    terminal_status = envelope.get('status')
    terminal_failure = terminal_status in {'failed', 'rejected', 'cancelled'} or (
        result.success is False and not result.partial
        and not result.metadata.get('waiting_for_input')
    )
    # A property-only projection must not replace other tool observations,
    # partial-result diagnostics, specific warnings, or a question awaiting input.
    if (envelope['success'] and terminal_status == 'completed'
            and not result.metadata.get('waiting_for_input')
              and not result.warnings
            and result.tool_results
              and all(item.tool_name == 'property_calculator' and not item.warnings
                      for item in result.tool_results)):
        display_answer = scientific_display_answer(result.tool_results, metrics=result.metadata.get('metrics'))
        if display_answer:
            # Keep final_answer as the authoritative structured audit payload.
            # The extra field is presentation-only and is consumed by Web.
            envelope['display_answer'] = display_answer
    if terminal_failure:
        # decision_a2 has its own transport serializer, so apply the same
        # terminal claim boundary as the legacy ChatHandler path before any
        # frame is sent to the browser.
        from .agent_result_presentation import admission_failure_content
        envelope['final_answer'] = admission_failure_content(handler, envelope, business_view)
        envelope['warnings'] = handler._sanitize_agent_warnings(
            envelope.get('warnings'), reject_claims=True,
        )
        if result.metadata.get('stop_reason') in {'web_clarification_changes_request', 'decision_input_budget_exceeded'}:
            from .decision_runtime import terminal_message_for_reason
            envelope['final_answer'] = terminal_message_for_reason(result.metadata['stop_reason'])
        if (business_view is not None and business_view.get('mixed_history_failure') is True
                and type(business_view.get('final_answer')) is str):
            envelope['final_answer'] = business_view['final_answer'] + '\n\n' + envelope['final_answer']
    if result.metadata.get('waiting_for_input'):
        envelope['status'] = 'waiting_for_input'
    if not terminal_failure:
        display_answer = web_scientific_display(result)
        if display_answer:
            envelope['display_answer'] = display_answer
        if business_view is not None:
            if business_view.get('final_answer') is not None:
                envelope['display_answer'] = business_view['final_answer']
                if business_view.get('suppress_raw_answer') is True:
                    envelope['final_answer'] = business_view['final_answer']
            if business_view.get('prefix'):
                envelope['display_answer'] = (business_view['prefix'] + '\n\n'
                    + envelope.get('display_answer', envelope['final_answer']))
            envelope['warnings'] = [*envelope['warnings'], *business_view.get('warnings', [])]
            if business_view['status'] == 'partial':
                envelope.update(status='partial', success=False, partial=True)
                terminal_status = 'partial'
    partial_view = None
    full_web = result.metadata.get('binding_profile') == 'medchat-web-v1'
    if full_web and terminal_status == 'partial' and not result.metadata.get('waiting_for_input'):
        from .agent_result_presentation import partial_projection
        if result.metadata.get('stop_reason') == 'decision_input_budget_exceeded':
            from .decision_runtime import terminal_message_for_reason
            envelope['display_answer'] = (terminal_message_for_reason('decision_input_budget_exceeded')
                + '\n\n' + envelope.get('display_answer', envelope['final_answer']))
        partial_view = partial_projection({**envelope,
            'final_answer': envelope.get('display_answer', envelope['final_answer'])},
            reason_in_answer=bool(result.success and business_view and business_view.get('prefix')
                                  and business_view['status'] == 'partial'))
        envelope['display_answer'] = partial_view['content']
        # A rejected lookup has no publishable record. Keep the audit payload
        # and step diagnostics in their structured fields, outside the reply.
        if (not business_view and len(result.tool_results) == 1
                and result.tool_results[0].tool_name == 'target_database_search'
                and not result.tool_results[0].success and not result.tool_results[0].data
                and (envelope.get('error') or {}).get('code') == 'validation_error'
                and web_display_observations(result) is not None):
            envelope['display_answer'] = '靶点检索未通过校验。请核对名称、编号和物种后重试。'
        envelope['failed_steps'] = partial_view['failed_steps']
        display_changed |= envelope['warnings'] != partial_view['warnings']
        envelope['warnings'] = partial_view['warnings']
    elif full_web:
        warnings = handler._sanitize_agent_warnings(envelope['warnings'])
        display_changed |= warnings != envelope['warnings']
        envelope['warnings'] = warnings
    # Bound before recursive sanitization/equality; never recurse over raw cycles.
    validate_json(envelope, max_bytes=4 * 1024 * 1024, max_nodes=65536,
                  reason='result_display_invalid')
    envelope = _presentation_admission(envelope)
    keyed = handler._sanitize_agent_event_keys(envelope, max_depth=16, max_items=256)
    bounded, changed = sanitize_bounded(keyed, max_depth=16, max_items=256, max_text_chars=16384)
    public = redact_sensitive(bounded)
    changed = changed or keyed != envelope or public != bounded or display_changed
    public['display_redacted_or_truncated'] = changed
    if changed:
        if full_web:
            public['warnings'] = public['warnings'][:19]
        public['warnings'].append(_DISPLAY_WARNING)
    # These top-level fields are always present and retain their contract types.
    terminal = {'type': 'complete', 'content': (public.get('display_answer', public['final_answer'])
                if full_web else public['final_answer']), 'trace_id': public['trace_id'],
                'status': public['status'], 'continuation_id': public['metadata'].get('continuation_id'),
                'display_redacted_or_truncated': changed}
    if partial_view is not None:
        terminal.update(partial=True, failed_steps=public['failed_steps'],
                        warnings=public['warnings'], error=public.get('error'))
    elif full_web and terminal_failure:
        # The complete frame must retain the same sanitized failure diagnostics
        # as agent_result; terminal-only consumers must not lose the error.
        terminal.update(warnings=public['warnings'], error=public.get('error'))
    return [json.dumps(frame, ensure_ascii=False, allow_nan=False) for frame in (public, terminal)]


async def _settle(task):
    """Cancel once, then let the harness persist cancellation/uncertain state."""
    if not task.done():
        task.cancel()
    # gather converts child cancellation to a result, so CancelledError here
    # unambiguously belongs to the caller and must be re-raised after cleanup.
    joined = asyncio.gather(task, return_exceptions=True)
    interrupted = False
    while not joined.done():
        try:
            await asyncio.shield(joined)
        except asyncio.CancelledError:
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError()
    with suppress(asyncio.CancelledError):
        task.result()


async def await_with_deadline(operation, *, timeout):
    """Preserve caller cancellation even if I/O finishes at the same time.

    Explicit wait avoids the wait_for completed-child/caller-cancel race on our
    Python 3.10 runtime. Every exit retains ownership until the operation settles.
    """
    try:
        pending = asyncio.ensure_future(operation)
    except BaseException:
        if inspect.iscoroutine(operation):
            operation.close()
        raise
    try:
        completed, _ = await asyncio.wait({pending}, timeout=timeout)
        if not completed:
            raise asyncio.TimeoutError()
        return pending.result()
    finally:
        await _settle(pending)


def _create_owned_task(coroutine, **kwargs):
    """Transfer coroutine ownership only when scheduling succeeds."""
    try:
        return asyncio.create_task(coroutine, **kwargs)
    except BaseException:
        coroutine.close()
        raise


class _ProjectionSender:
    def __init__(self, websocket):
        self.websocket = websocket
        self.scope = getattr(websocket, 'scope', {})
        self.stopped = False

    @property
    def result_format(self):
        return getattr(self.websocket, 'result_format', None)

    async def send_text(self, text):
        if self.stopped:
            raise ConnectionError('Decision projection delivery stopped')
        await await_with_deadline(self.websocket.send_text(text), timeout=SEND_TIMEOUT_SECONDS)


async def _prepare_result_frames(handler, result, display_changed, *, websocket, store,
                                 business_view=None):
    """Freeze presentation once and settle private snapshot I/O before sending.

    This uses a separate settled call: the scientific worker ledger is already
    sealed, and a display snapshot never acquires tool/continuation authority.
    """
    if getattr(websocket, 'result_format', None) != 'summary_details_v1':
        return _result_frame(handler, result, display_changed,
            **({'business_view': business_view} if business_view is not None else {}))
    from dataclasses import replace
    from src.agent.persistence.result_details import publish_result_details
    from src.agent.scientific_session.decision_execution import settle_owned_call
    from .result_summary import prepare_summary, encode_summary

    def prepare():
        projected_result = result
        # Runtime-generated failures may predate entry to the full-Web loop.
        # Add only a presentation binding; do not mutate durable runtime state.
        if not result.tool_results and 'binding_profile' not in result.metadata:
            projected_result = replace(result, metadata={**result.metadata,
                'binding_profile': 'medchat-web-v1'})
        frame, payload = prepare_summary(handler, projected_result, business_view=business_view)
        frame['display_redacted_or_truncated'] |= display_changed
        reference = None
        if payload is not None:
            try:
                reference = publish_result_details(store, result.trace_id,
                    session_id=websocket.scope.get('agent_session_id'), payload=payload)
            except Exception:
                # No exception text, paths or partial snapshot enter the UI.
                reference = None
        return encode_summary(frame, details_reference=reference,
                              details_error=frame.pop('_details_error', None))

    # Empty control/ordinary results have no snapshot I/O. In particular, a
    # capacity rejection must not queue behind the workers it is rejecting.
    return await settle_owned_call(prepare) if result.tool_results else prepare()


async def _deliver_result(handler, websocket, frames, execution):
    """Publish an intermediate result, drain its projection, then queue completion."""
    sender = _ProjectionSender(websocket)

    async def project_after_result():
        # Establish task ownership before publishing an intermediate result.
        # Scheduling failure can then be finalized once by the runtime, without
        # replacing an already displayed outcome. Projection still follows result
        # delivery, and completion is queued only after the projection drains.
        await sender.send_text(frames[0])
        await handler._send_reference_candidate_events(sender, execution, strict_transport=True)
        if (execution.get('metadata', {}).get('binding_profile') == 'medchat-web-v1'
                and execution.get('status') in {'completed', 'partial'}):
            rag_count = execution['metadata'].get('task_requirements', {}).get(
                'request', {}).get('metadata', {}).get('rag_count')
            if type(rag_count) is int and 1 <= rag_count <= 20:
                try:
                    audit = json.loads(execution['final_answer'])
                    approved = [block for block in audit['observations']
                        if block.get('tool') == 'rag_search' and block.get('status') == 'succeeded'
                        and type(block.get('data')) is list]
                except (ValueError, TypeError, KeyError):
                    approved = []
                cards = {'tool_results': {'rag_search': {'success': True,
                    'data': [row for block in approved for row in block['data']]}}}
                _, warnings = await handler._send_agent_rag_results(sender, cards, rag_count)
                for warning in warnings:
                    await sender.send_text(json.dumps({'type':'status', 'stage':'retrieval_cards',
                        'message':warning}, ensure_ascii=False))

    # The loop's worker ledger is already sealed. Retain this separate async
    # child without cancelling it: cancellation of a to_thread wrapper is not
    # proof that its reference/store worker exited. Never close the shared pool.
    projection = _create_owned_task(project_after_result(), name='decision-reference-projection')
    try:
        await asyncio.shield(projection)
    except asyncio.CancelledError:
        sender.stopped = True
        try:
            await finish_on_cancel(projection)
        except (Exception, asyncio.CancelledError):
            pass  # Child is settled; original caller cancellation stays authoritative.
        raise
    await sender.send_text(frames[1])


async def process_decision_message(handler, websocket, *, context, decision_loop,
                                   request_kind, allowed_tools, required_tools,
                                   requirements=None, continuation_id=None, clarified_query=None,
                                   worker_owner=None, cancel_event=None,
                                   admission_carry=None, admission_exchange=None,
                                   web_projection=None, reference_claim=None):
    """Server binds identity/permissions; scientific text comes only from harness.

    Disconnect/send timeout propagates to the caller after cancellation settles.
    Cancellation does not prove a non-cooperative external tool has stopped; the
    harness retains its existing uncertain-state semantics and no replay occurs.
    """
    if not context.user_id or not context.session_id:
        raise ValueError('Server-bound user and session are required')
    buffer = _EventBuffer()

    def on_event(event):
        if request_kind == 'chat' and getattr(decision_loop, 'binding_profile', None) == 'medchat-web-v1':
            # Pi lifecycle records remain durable, but an ordinary exchange
            # must not show the scientific execution widget in the main UI.
            return
        buffer.publish(lambda: _event_frame(handler, event, getattr(websocket, 'result_format', None)))

    async def run():
        try:
            return await decision_loop.run(context, request_kind=request_kind,
                allowed_tools=allowed_tools, required_tools=required_tools,
                requirements=requirements, continuation_id=continuation_id,
                clarified_query=clarified_query,
                event_bus=AgentEventBus(on_event=on_event, state_store=decision_loop.store),
                **({'reference_claim': reference_claim} if reference_claim is not None else {}),
                **({'admission_carry': admission_carry, 'admission_exchange': admission_exchange}
                   if admission_carry is not None else {}),
                **({'worker_owner': worker_owner} if worker_owner is not None else {}))
        except WorkerCleanupError:
            # A failed join is not a terminal result. The runtime must retain
            # this owner and its lease; never display completion here.
            raise
        except Exception:
            result = _failure(context, 'ordinary_admission_persistence_failed'
                              if admission_carry is not None else 'decision_execution_failed')
            if admission_carry is not None:
                result.metadata['ordinary_admission'] = dict(version='1',
                    intent_requests=admission_carry.intent_requests,
                    intent_record=admission_carry.intent_record(), stage='failed',
                    reason='ordinary_admission_persistence_failed')
                # A final checkpoint write can fail after the real model-call
                # facts were committed. Preserve only those actual durable
                # facts; no second Session, execution, or invented receipt.
                result.metadata.update(_durable_admission_facts(
                    decision_loop.store, context.trace_id, admission_carry))
                result.metadata['ordinary_admission'].update(stage='failed',
                    reason='ordinary_admission_persistence_failed')
            return result
        finally:
            buffer.finish()

    async def send(text):
        await await_with_deadline(websocket.send_text(text), timeout=SEND_TIMEOUT_SECONDS)

    task = watcher = None

    async def watch_cancel():
        await cancel_event.wait()
        if not task.done():
            task.cancel()

    display_changed = False
    try:
        task = _create_owned_task(run(), name='isolated-decision-chat')
        if cancel_event is not None:
            watcher = _create_owned_task(watch_cancel())
        try:
            while True:
                frame = await buffer.get()
                if frame is None:
                    break
                text, changed = frame
                display_changed |= changed
                await send(text)
            result = await task
        except _DeliveryError as exc:
            buffer.close()
            await _settle(task)
            result = _failure(context, str(exc))
            display_changed = True
    finally:
        buffer.close()
        try:
            if task is not None:
                await _settle(task)
        finally:
            if watcher is not None:
                await _settle(watcher)

    try:
        business_view = None
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        if web_projection is not None:
            from src.agent.scientific_session.decision_execution import settle_owned_call
            business_view = await settle_owned_call(lambda: web_projection.capture(
                result, context=context, reverse_count=handler._reverse_display_count(context.query),
                reverse_restricted=handler._reverse_display_restricted(context.query)))
        if web_projection and web_projection.card_metrics and context.resolved_molecule:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError()
            await handler.decision_runtime.complete_interpretation(
                result, context, web_projection, business_view, web_projection.card_metrics)
        # The Pi-loop watcher is already drained. A cancellation arriving while
        # a physical business projection settles must still prevent publication.
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
        frames = await _prepare_result_frames(handler, result, display_changed,
            websocket=websocket, store=decision_loop.store, business_view=business_view)
        if web_projection and (activity := web_projection.entry.get('activity_evidence')):
            # Only this rendered list establishes ordinal authority. A ranked,
            # truncated or replaced summary can have a different row order.
            rows = activity['observations'][0]['data']
            block = _activity_display_answer(rows, concise=True)
            frame = json.loads(frames[0])
            if (activity['trace_id'] == result.trace_id and block
                    and frame.get('status') in {'completed', 'partial'}
                    and block in (frame.get('display_answer') or '')):
                web_projection.entry['activity_display_order'] = [r['smiles'] for r in activity_display_rows(rows)]
        if cancel_event is not None and cancel_event.is_set():
            raise asyncio.CancelledError()
    except Exception:
        result = _failure(context, 'result_display_invalid')
        frames = await _prepare_result_frames(handler, result, True,
            websocket=websocket, store=decision_loop.store)
    execution = {**result.to_legacy_dict(), 'trace_id': result.trace_id}
    if getattr(websocket, 'result_format', None) != 'summary_details_v1':
        validate_json(execution, max_bytes=4 * 1024 * 1024, max_nodes=65536,
                      reason='result_display_invalid')
    # Opt-in preparation already validates each observation and its envelope,
    # including capacity fallback. This duplicated legacy index is internal:
    # reference/candidate/RAG projection must still receive the complete result.
    await _deliver_result(handler, websocket, frames, _presentation_admission(execution))
    return result
