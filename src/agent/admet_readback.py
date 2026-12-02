"""Bind ADMET read operations to accepted rows in their original display order."""
from __future__ import annotations

import math
import re
from decimal import Decimal


_ENDPOINT = re.compile(r'[A-Za-z0-9_-]{1,100}')
PAIR_DIFFERENCES = ('subtract', 'absolute_difference')
READ_FIELDS = ('value', 'compare', 'explain', *PAIR_DIFFERENCES)
ENDPOINT_ALIASES = {'herg': 'hERG', 'dili': 'DILI', '水溶解度': 'Solubility_AqSolDB',
                    '溶解度': 'Solubility_AqSolDB', '水溶性': 'Solubility_AqSolDB',
                    '肝毒性': 'DILI', '肝损伤': 'DILI', '半衰期': 'Half_Life_Obach'}
READ_INSTRUCTION = (
    'For a simple ADMET read, return finish/chat with text containing only '
    '{"source":"admet","field":"...","positions":[],"endpoints":[],'
    '"scope":"existing","remaining":""}. Return the matching field, exact endpoint IDs and '
    '1-based candidate positions in requested order; the server supplies the values. '
    'Choose value for numbers, explain for meanings, compare for extrema or ordering. '
    'For the signed difference A minus B, including "subtract B from A", choose subtract and positions [A,B] '
    'in operand order. For how far apart two scores are choose absolute_difference. Both difference fields '
    'also report the values and which is higher. For missing operands use only unambiguous prior focus. '
    'Reuse focus for omitted subjects and endpoints. Include all positions for the whole batch. '
    'Leave ambiguous singular references empty. Never turn a rerun or a new molecule into a read.')


def valid_admet_read(read):
    return (set(read) == {'source', 'field', 'positions', 'endpoints', 'scope', 'remaining'}
            and read['source'] == 'admet' and read['field'] in READ_FIELDS
            and read['scope'] in ('current', 'existing') and isinstance(read['remaining'], str)
            and isinstance(read['positions'], list) and all(type(i) is int for i in read['positions'])
            and isinstance(read['endpoints'], list)
            and all(isinstance(key, str) and _ENDPOINT.fullmatch(key) for key in read['endpoints']))


_KNOWN = {
    'DILI': ('classification', '药物性肝损伤', '-'),
    'hERG': ('classification', 'hERG 通道阻断', '-'),
    'Solubility_AqSolDB': ('regression', '水溶解度', 'log(mol/L)'),
    'Half_Life_Obach': ('regression', '半衰期', 'hr'),
}


def _rows(evidence, session_id):
    if (not session_id or not isinstance(evidence, dict) or evidence.get('session_id') != session_id
            or not evidence.get('trace_id')):
        return []
    rows = evidence.get('candidates')
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not row.get('canonical_smiles') for row in rows):
        return []
    return rows


def _prediction(row):
    if any(isinstance(source, dict) and source.get('tool_name') == 'admet_predictor'
           and source.get('evidence_id') for source in row.get('sources', [])):
        return row.get('admet') or {}
    return {}


def admet_read_catalog(evidence, session_id):
    rows = _rows(evidence, session_id)
    endpoints = set()
    for row in rows:
        prediction = _prediction(row)
        endpoints.update(prediction.get('endpoints', {}))
        endpoints.update(prediction.get('invalid_endpoints', []))
    if not endpoints:
        return None
    return {'rows': [{'position': i, 'smiles': row['canonical_smiles']} for i, row in enumerate(rows, 1)],
            'endpoints': sorted(endpoints)}


def _endpoint_value(name, detail):
    if not isinstance(detail, dict):
        return None
    value, unit, kind = detail.get('value'), detail.get('unit'), detail.get('task_type')
    if type(value) not in (int, float) or not math.isfinite(value) or not isinstance(unit, str):
        return None
    if kind not in ('regression', 'classification') or (kind == 'classification' and not 0 <= value <= 1):
        return None
    known = _KNOWN.get(name)
    if known and (kind != known[0] or not (
            unit == known[2] or kind == 'classification' and unit == 'probability')):
        return None
    if name == 'Half_Life_Obach' and value < 0:
        return None
    return value


def read_admet_evidence(evidence, session_id, *, operation, endpoints, positions, quoted_values=None,
                        full_precision=False, values_only=False):
    """Render trusted endpoint values. Arguments describe what to read; they carry no measurements."""
    rows = _rows(evidence, session_id)
    if not rows or not any(_prediction(row) for row in rows):
        return {'content': '无法核对本轮候选的 ADMET 预测记录。', 'status': 'not_calculated'}
    if (operation not in READ_FIELDS or not isinstance(endpoints, list) or not endpoints
            or any(not isinstance(key, str) or not _ENDPOINT.fullmatch(key) for key in endpoints)):
        return {'content': '请指定要查看的 ADMET 端点。', 'status': 'needs_clarification'}
    if not isinstance(positions, list) or any(type(i) is not int or not 1 <= i <= len(rows) for i in positions):
        return {'content': f'本批有 {len(rows)} 个候选，请核对编号。', 'status': 'needs_clarification'}
    if operation in PAIR_DIFFERENCES and (len(positions) != 2 or positions[0] == positions[1]):
        return {'content': '请指定求差的两个不同候选及其顺序。', 'status': 'needs_clarification'}
    if not positions and len(rows) > 1 and operation != 'compare':
        return {'content': '想查看本批的哪个候选？请提供编号或结构。', 'status': 'needs_clarification'}
    positions = list(dict.fromkeys(positions or range(1, len(rows) + 1)))
    if operation == 'compare' and len(positions) < 2:
        return {'content': '比较需要至少两个候选。', 'status': 'needs_clarification'}

    lines, missing = [], False
    scores = {key: [] for key in endpoints}
    explanations = {}
    for i in positions:
        row = rows[i - 1]
        subject = row['canonical_smiles']
        prediction = _prediction(row)
        version = prediction.get('model_version')
        model = f'（ADMET-AI {version}）' if version and operation == 'explain' else ''
        lines.append(f'候选 {i} `{subject}`{model}')
        for key, values in scores.items():
            detail = prediction.get('endpoints', {}).get(key)
            value = _endpoint_value(key, detail)
            if key in prediction.get('invalid_endpoints', []):
                lines.append(f'{key} 的模型输出超出物理范围，预测不可用。')
                missing = True
            elif value is None:
                lines.append(f'{key} 未返回可核对的预测值。')
                missing = True
            else:
                kind, unit = detail['task_type'], detail['unit']
                display = str(value) if full_precision else format(value, '.4g' if quoted_values else '.8g')
                if quoted_values and key in quoted_values and float(display) != quoted_values[key]:
                    lines.append(f'{key} 的引用数值与上一轮显示值 {display} 不一致。')
                    missing = True
                else:
                    values.append((value, subject, (kind, unit, version)))
                    label = '分类预测' if kind == 'classification' else '回归预测'
                    suffix = f' {unit}' if unit != '-' else ''
                    lines.append(f'{key}（{label}）为 {display}{suffix}。')
                if operation == 'explain':
                    name = _KNOWN.get(key, (None, key, None))[1]
                    if kind == 'classification':
                        explanations[key] = f'{name}的分类分数是模型输出。'
                        explanations['calibration'] = '该端点记录未提供概率校准证据，不能由此推断人体事件发生概率。'
                    else:
                        explanations[key] = f'{name}的回归值是模型对该端点的数值估计，实验测量需要单独核实。'
    if operation != 'explain' and len(positions) > 1 and (operation in PAIR_DIFFERENCES or not values_only):
        for key, values in scores.items():
            if len(values) != len(positions):
                continue
            if len({item[2] for item in values}) > 1 or any(not item[2][2] for item in values):
                lines.append(f'{key} 的任务、单位或模型版本不同，无法直接比较。')
                missing = True
                continue
            if operation in PAIR_DIFFERENCES:
                left, right = (Decimal(str(value)) for value, _, _ in values)
                delta = left - right
                unit = values[0][2][1]
                suffix = f' {unit}' if unit not in ('-', 'probability') else ''
                label = f'记录值差（第 {positions[0]} 项 − 第 {positions[1]} 项）'
                if operation == 'absolute_difference':
                    label, delta = '记录值的绝对差', abs(delta)
                displayed = format(delta, 'g' if full_precision else '.8g') if delta else '0'
                lines.append(f'{key} {label} = {displayed}{suffix}。')
                if values_only:
                    continue
            low = min(value for value, _, _ in values)
            high = max(value for value, _, _ in values)
            if low == high:
                lines.append(f'{key} 的记录值相同。')
            else:
                minima = '、'.join(s for value, s, _ in values if value == low)
                maxima = '、'.join(s for value, s, _ in values if value == high)
                lines.append(f'{key} 最高为 {maxima}，最低为 {minima}。')
    if operation == 'value' and len(scores) > 1 and not missing:
        lines.append('所请求的端点均已返回。')
    lines.extend(explanations.values())
    return {'content': '\n'.join(lines), 'status': 'partial' if missing else 'completed', 'reused_evidence': evidence}
