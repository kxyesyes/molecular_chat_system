"""Read-only follow-up over target-design candidate evidence.

This module never calls a scientific tool.  It only accepts validated
observations already produced in the current Web session and explains when a
requested evidence-weighted ranking is incomplete.
"""
from __future__ import annotations

from copy import deepcopy
import math
import re
from collections import OrderedDict

from rdkit import Chem

from src.agent.persistence.redaction import contains_secret_material


_MAX_CANDIDATES = 32


def _canonical(value):
    if not isinstance(value, str) or not value or len(value) > 8192:
        return None
    try:
        molecule = Chem.MolFromSmiles(value)
        return Chem.MolToSmiles(molecule) if molecule is not None else None
    except (TypeError, ValueError):
        return None


def _accepted(item, tool_name):
    if not isinstance(item, dict) or item.get("tool_name") != tool_name:
        return False
    quality, provenance = item.get("quality"), item.get("provenance")
    return (item.get("status") == "succeeded" and item.get("success") is True
            and item.get("error") is None and isinstance(quality, dict)
            and quality.get("validated") is True and isinstance(quality.get("evidence_id"), str)
            and isinstance(provenance, dict) and provenance.get("tool_name") == tool_name
            and bool(provenance.get("input_digest"))
            and not quality.get("demo_mode") and not quality.get("fallback_used")
            and provenance.get("demo_mode") is not True
            and provenance.get("fallback_used") is not True)


def _safe_number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def hydrophobic_comparison(evidence, session_id):
    """Compare only two session-bound, accepted calculated logP observations."""
    rows = evidence.get('candidates') if isinstance(evidence, dict) else None
    if (not session_id or not isinstance(evidence, dict) or evidence.get('session_id') != session_id
            or not evidence.get('trace_id') or not isinstance(rows, list) or len(rows) != 2
            or any(not isinstance(row, dict) or not isinstance(row.get('canonical_smiles'), str)
                   or not isinstance(row.get('properties'), dict)
                   or _safe_number(row['properties'].get('logp')) is None
                   or not any(isinstance(source, dict) and source.get('tool_name') == 'property_calculator'
                              and source.get('evidence_id') for source in row.get('sources', []))
                   for row in rows)):
        return None
    left, right = rows
    a, b = left['properties']['logp'], right['properties']['logp']
    values = f"`{left['canonical_smiles']}` 的计算 logP 为 {a:.6g}，`{right['canonical_smiles']}` 为 {b:.6g}。"
    if a == b:
        comparison = '显示的 logP 相同，舍入精度不足以判断亲脂性差异。'
    else:
        winner = left if a > b else right
        comparison = f"按计算 logP 比较，`{winner['canonical_smiles']}` 更亲脂。"
    return values + comparison + '计算 logP 不是水溶解度测量；电离状态和溶液条件也会影响实际表现。'


def _add_source(row, item):
    source = {"tool_name": item["tool_name"], "evidence_id": item["quality"]["evidence_id"]}
    row.setdefault("sources", []).append(source)


def accepted_generated_candidate_evidence(result, query, session_id):
    """Bind one validated generation-only candidate to its requested target."""
    from src.agent.contracts.candidates import CandidateSet
    from src.agent.contracts.target_request import analyze_target_request
    from src.agent.validators.molecule_candidates import CandidateValidationUnavailable
    from src.agent.validators.result_validator import AgentResultValidator
    if not isinstance(result, dict) or not session_id or not result.get('trace_id'):
        return None
    sequence = result.get('tool_result_sequence')
    if not isinstance(sequence, list) or any(isinstance(item, dict) and item.get('tool_name') == 'activity_predictor' for item in sequence):
        return None
    generated = [item for item in sequence if _accepted(item, 'llm_molecular_generator')]
    target = analyze_target_request(query)
    if len(generated) != 1 or target.needs_clarification:
        return None
    try:
        candidates = CandidateSet.from_dict(generated[0]['data'])
        AgentResultValidator._revalidate_candidate_set(candidates, trusted_checkpoint=False)
    except (ValueError, TypeError, CandidateValidationUnavailable):
        return None
    if len(candidates.candidates) != 1:
        return None
    return {'session_id': session_id, 'trace_id': result['trace_id'], 'target': target.targets[0],
            'smiles': candidates.candidates[0].canonical_smiles}


def admet_readback_fields(admet):
    """Detach the public readback fields of an already verified ADMET row."""
    total, risk = (_safe_number(admet.get(key)) for key in ("total_endpoints", "risk_count"))
    prediction = {"total_endpoints": total, "risk_count": risk}
    if isinstance(admet.get('model_version'), str) and len(admet['model_version']) <= 40:
        prediction['model_version'] = admet['model_version']
    ids, endpoints = admet.get('risk_endpoint_ids'), admet.get('endpoints')
    if (isinstance(ids, list) and isinstance(endpoints, dict)
            and len(ids) <= 64 and all(isinstance(i, str) and i in endpoints for i in ids)):
        names = [endpoints[i].get('name', i) for i in ids if isinstance(endpoints[i], dict)]
        if len(names) == len(ids) and all(isinstance(n, str) and len(n) <= 160 for n in names):
            prediction['risk_names'] = names
        threshold = _safe_number(admet.get('risk_threshold'))
        endpoint_records = {}
        invalid_endpoints = []
        if len(endpoints) <= 100:
            for key, endpoint in endpoints.items():
                if (not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', key)
                        or not isinstance(endpoint, dict) or endpoint.get('source') != 'admet_ai_model'):
                    continue
                if endpoint.get('validity') == 'out_of_range':
                    invalid_endpoints.append(key)
                    continue
                number = _safe_number(endpoint.get('value'))
                unit = endpoint.get('unit')
                task, category = endpoint.get('task_type'), endpoint.get('category')
                # Older DILI classifiers emitted a dimensionless score without a unit.
                if unit is None and key == 'DILI' and task == 'classification' and category == 'Toxicity':
                    unit = '-'
                if number is None or not isinstance(unit, str) or len(unit) > 80:
                    continue
                record = {'value': number, 'unit': unit, 'task_type': task}
                dataset_url = endpoint.get('dataset_url')
                if (isinstance(dataset_url, str) and len(dataset_url) <= 256
                        and dataset_url.startswith('https://tdcommons.ai/')):
                    record['dataset_url'] = dataset_url
                adverse = (task == 'classification' and (category == 'Toxicity'
                    or any(marker in key for marker in ('CYP', 'Pgp', 'hERG', 'DILI', 'NR-', 'SR-'))))
                if (adverse and threshold is not None and 0 <= threshold <= 1 and 0 <= number <= 1
                        and (key in ids) == (number >= threshold)):
                    record.update(threshold=threshold, hit=number >= threshold)
                endpoint_records[key] = record
            prediction['endpoints'] = endpoint_records
            prediction['invalid_endpoints'] = invalid_endpoints
    return prediction


def accepted_candidate_evidence(result, query, session_id):
    """Detach validated candidate/property/ADMET observations for later display."""
    if not isinstance(result, dict) or not isinstance(session_id, str) or not session_id:
        return None
    sequence = result.get("tool_result_sequence")
    if not isinstance(sequence, list) or not result.get("trace_id"):
        return None
    candidates = OrderedDict()

    def row_for(smiles):
        canonical = _canonical(smiles)
        if canonical is None:
            return None
        if canonical not in candidates:
            if len(candidates) >= _MAX_CANDIDATES:
                return None
            candidates[canonical] = {"canonical_smiles": canonical}
        return candidates[canonical]

    for item in sequence:
        tool = item.get("tool_name") if isinstance(item, dict) else None
        if tool not in {"property_calculator", "admet_predictor", "candidate_ranker"}:
            continue
        if not _accepted(item, tool):
            continue
        data = item.get("data")
        if tool in {"property_calculator", "admet_predictor"}:
            if not isinstance(data, list):
                continue
            for value in data:
                if not isinstance(value, dict):
                    continue
                row = row_for(value.get("smiles"))
                if row is None:
                    continue
                if tool == "property_calculator":
                    properties = value.get("properties")
                    if not isinstance(properties, dict):
                        continue
                    mw, logp = (_safe_number(properties.get(key)) for key in ("molecular_weight", "logp"))
                    if mw is None or logp is None:
                        continue
                    row["properties"] = {"molecular_weight": mw, "logp": logp}
                    raw = value.get("raw_properties")
                    if isinstance(raw, dict):
                        row["raw_properties"] = {key: raw[key] for key in ("molecular_weight", "logp")
                                                 if _safe_number(raw.get(key)) is not None}
                    tpsa = _safe_number(properties.get('tpsa'))
                    if tpsa is not None and isinstance(query, str) and re.search(r'(?<![A-Za-z0-9_])TPSA(?![A-Za-z0-9_])', query, re.I):
                        row['properties']['tpsa'] = tpsa
                    for key, pattern in (
                        ('hbd', r'(?<![A-Za-z0-9_])HBD(?![A-Za-z0-9_])|氢键(?:供体|供受体)'),
                        ('hba', r'(?<![A-Za-z0-9_])HBA(?![A-Za-z0-9_])|氢键(?:受体|供受体|供体(?:数|数量)?(?:和|与|、)受体)'),
                    ):
                        count = _safe_number(properties.get(key))
                        if (isinstance(query, str) and re.search(pattern, query, re.I)
                                and count is not None and count >= 0 and count == int(count)):
                            row['properties'][key] = int(count)
                else:
                    admet = value.get("admet")
                    if not isinstance(admet, dict):
                        continue
                    row["admet"] = admet_readback_fields(admet)
                _add_source(row, item)
        else:
            if not isinstance(data, dict):
                continue
            ranked = data.get("ranked_candidates")
            if not isinstance(ranked, list) or len(ranked) > _MAX_CANDIDATES:
                continue
            for value in ranked:
                if not isinstance(value, dict):
                    continue
                row = row_for(value.get("canonical_smiles") or value.get("smiles"))
                rank, score = (_safe_number(value.get(key)) for key in ("rank", "score"))
                if row is None or rank is None or score is None:
                    continue
                row["baseline_rank"] = int(rank)
                row["baseline_score"] = score
                details = value.get("ranking_evidence")
                if isinstance(details, dict):
                    row["ranking_evidence"] = deepcopy(details)
                _add_source(row, item)

    if len(candidates) == 0 or not any(row.get("sources") for row in candidates.values()):
        return None
    payload = {"session_id": session_id, "trace_id": result["trace_id"],
               "query": query if isinstance(query, str) else "",
               "candidates": list(candidates.values())}
    generators = [item for item in sequence if _accepted(item, "llm_molecular_generator")]
    if len(generators) == 1:
        generated = generators[0].get("data", {}).get("candidates")
        if isinstance(generated, list):
            order = [_canonical(item.get("canonical_smiles")) if isinstance(item, dict) else None
                     for item in generated]
            if (len(order) == len(candidates) and None not in order
                    and len(set(order)) == len(order) and set(order) == set(candidates)):
                payload["generated_order"] = order
    return checked_candidate_snapshot(payload)


def checked_candidate_snapshot(payload):
    encoded = str(payload)
    if len(encoded.encode("utf-8")) > 262144 or contains_secret_material(encoded):
        return None
    return payload


def ranked_candidates(evidence, session_id):
    """Use original card order, independent of rank or the order of observations."""
    if (not session_id or not isinstance(evidence, dict) or evidence.get('session_id') != session_id
            or not evidence.get('trace_id') or evidence.get('generation_scope_verified') is not True):
        return []
    order = evidence.get('generated_order')
    rows = evidence.get('candidates')
    if (not isinstance(order, list) or not order or not isinstance(rows, list) or len(order) != len(rows)
            or not all(isinstance(value, str) and value for value in order) or len(set(order)) != len(order)):
        return []
    indexed = {row['canonical_smiles']: row for row in rows
               if isinstance(row, dict) and isinstance(row.get('canonical_smiles'), str)}
    if set(indexed) != set(order) or not any('baseline_rank' in row for row in rows):
        return []
    return [indexed[smiles] for smiles in order]


def ranking_explanation(rows, numbers, operation, claimed=None):
    """Report only the scores that were used by the original ranker."""
    if any(not 1 <= n <= len(rows) for n in numbers):
        return {'content': '无法对应所指候选，请核对上一轮展示的候选序号。', 'status': 'not_calculated'}
    selected = [rows[n - 1] for n in numbers]
    if operation == 'admet_score':
        number, row = numbers[0], selected[0]
        details = row.get('ranking_evidence')
        score = _safe_number(details.get('admet_score')) if isinstance(details, dict) else None
        if score is None or not 0 <= score <= 1:
            return {'content': '该候选缺少可核对的 ADMET 排序分项，不能判断其安全性；未重新预测。',
                    'status': 'partial'}
        mismatch = claimed is not None and abs(claimed - score) > 0.000001
        discrepancy = '问题中的分数与记录不一致。' if mismatch else ''
        return {'content': f"候选 {number} `{row['canonical_smiles']}` 的 ADMET 排序分项为 {score:.6g}。"
                + discrepancy + '这项分数概括预测的风险筛查阈值命中情况，不能说明分子完全安全，'
                '也不是人体安全概率。未命中不等于没有风险；仍需结合模型适用范围、暴露条件和实验结果判断。'
                '未重新预测。', 'status': 'completed'}
    lines, all_contributions = [], []
    for number, row in zip(numbers, selected):
        details = row.get('ranking_evidence')
        weights = details.get('weights_used') if isinstance(details, dict) else None
        scores = [details.get(k) for k in ('property_score', 'admet_score', 'activity_score')] if isinstance(details, dict) else []
        used = [weights.get(k) for k in ('properties', 'admet', 'activity')] if isinstance(weights, dict) else []
        total = _safe_number(row.get('baseline_score'))
        rank = row.get('baseline_rank')
        if (len(scores) != 3 or len(used) != 3 or total is None or type(rank) is not int
                or any(_safe_number(v) is None or not 0 <= v <= 1 for v in scores + used)
                or abs(sum(s * w for s, w in zip(scores, used)) - total) > 0.000002):
            return {'content': '上一轮缺少可核对的完整排序分项，无法解释这两个候选的分数；未重新计算。',
                    'status': 'partial'}
        contributions = [s * w for s, w in zip(scores, used)]
        all_contributions.append(contributions)
        lines.append(f"候选 {number} `{row['canonical_smiles']}`：第 {rank} 名，总分 {total:.6g}；"
                     + '；'.join(f'{label} {score:.6g} × {weight:.6g} = {part:.6g}'
                                for label, score, weight, part in zip(
                                    ('性质', 'ADMET', '活性'), scores, used, contributions)) + '。')
    relation = '确实排在前面' if selected[0]['baseline_rank'] < selected[1]['baseline_rank'] else '并未排在前面'
    differences = [a - b for a, b in zip(*all_contributions)]
    comparison = '；'.join(f'{label}贡献差 {difference:+.6g}' for label, difference in
                          zip(('性质', 'ADMET', '活性'), differences))
    introduction = f'按上一轮实际排序，候选 {numbers[0]} 相对候选 {numbers[1]} {relation}。'
    return {'content': introduction + '\n\n' + '\n\n'.join(lines)
            + f'\n\n候选 {numbers[0]} 相对候选 {numbers[1]}：{comparison}；正值有利于前者。'
            + '\n\n分项是该次排序使用的归一化得分；这是固定权重的研究优先级，不代表实验验证。未重新计算。',
            'status': 'completed'}


def _review_row(row):
    from .admet_readback import _prediction
    prediction = _prediction(row)
    return {'canonical_smiles': row['canonical_smiles'], 'baseline_rank': row.get('baseline_rank', '未记录'),
            'properties': row.get('properties'),
            'admet': {key: prediction.get(key) for key in ('risk_count', 'total_endpoints')}}


def review_batch(evidence, session_id):
    """Read only the latest result or its bound, display-only ranking summary."""
    from .admet_readback import _rows
    rows = _rows(evidence, session_id)
    if len(rows) == 1:
        return evidence.get('ranking_review', [])
    if not any('baseline_rank' in row for row in rows):
        return []
    if evidence.get('generated_order'):
        rows = ranked_candidates(evidence, session_id)
    return [_review_row(row) for row in rows]


def bind_ranking_review(previous, current, session_id):
    """Keep an adjacent single prediction with its ranked parent, never as tool input."""
    from .admet_readback import _rows, _prediction
    rows = _rows(current, session_id)
    if (len(rows) != 1 or 'properties' in rows[0] or 'baseline_rank' in rows[0] or not _prediction(rows[0])):
        return
    batch = review_batch(previous, session_id)
    matches = [i for i, row in enumerate(batch) if row['canonical_smiles'] == rows[0]['canonical_smiles']]
    if len(matches) == 1:
        merged = deepcopy(batch)
        merged[matches[0]]['admet'] = _review_row(rows[0])['admet']
        current['ranking_review'] = merged


def candidate_property_rows(evidence, owner):
    """Read a candidate table only when each displayed row cites its property's producer."""
    if not owner or not isinstance(evidence, dict) or evidence.get('session_id') != owner or not evidence.get('trace_id'):
        return []
    candidates = evidence.get('candidates')
    if not isinstance(candidates, list) or not candidates or not all(isinstance(row, dict)
            and isinstance(row.get('canonical_smiles'), str) and isinstance(row.get('properties'), dict)
            and row['properties'] and isinstance(row.get('sources'), list)
            and any(isinstance(source, dict) and source.get('tool_name') == 'property_calculator'
                    and isinstance(source.get('evidence_id'), str) and source['evidence_id']
                    for source in row['sources']) for row in candidates):
        return []
    by_smiles = {row['canonical_smiles']: row for row in candidates}
    order = evidence.get('generated_order') or list(by_smiles)
    if (not isinstance(order, list) or len(order) != len(candidates)
            or not all(isinstance(s, str) for s in order) or set(order) != set(by_smiles) or len(by_smiles) != len(order)):
        return []
    return [by_smiles[s] for s in order]


def screen_bounds(query):
    """Only conjunctive limits with complete numeric operands can be evaluated here."""
    from .property_constraints import requested_property_bounds
    bounds, unknown = requested_property_bounds(query)
    if (unknown or any(b['metric'] not in ('molecular_weight', 'logp') for b in bounds)
            or len(bounds) > 1 and re.search(r'或|\bor\b|\|\|', query, re.I)):
        return None
    return bounds


def screen_generated_candidates(rows, bounds):
    """Recheck every row at original precision and preserve uncertainty on old rounded observations."""
    from .property_constraints import check_reported_property_bounds
    label = {'molecular_weight': '分子量', 'logp': 'logP'}
    conditions = ' 且 '.join(f"{label[b['metric']]} {b['operator']} {b['threshold']}"
                             + (' Da' if b['metric'] == 'molecular_weight' else '') for b in bounds)
    lines = [f'按已计算的性质筛选，条件为 {conditions}。']
    incomplete = matched = False
    for position, row in enumerate(rows, 1):
        checks = check_reported_property_bounds(bounds, row)
        states = [check['satisfied'] for check in checks]
        status = '不满足' if False in states else '未验证' if None in states else '满足'
        incomplete |= status == '未验证'
        matched |= status == '满足'
        props = {**row['properties'], **{c['metric']: c['value'] for c in checks if c['value'] is not None}}
        lines.append(f"候选 {position} `{row['canonical_smiles']}`：分子量 {props.get('molecular_weight', '未返回')} Da，"
                     f"logP {props.get('logp', '未返回')}；{status}。")
    if not matched and not incomplete:
        lines.append('没有候选满足全部条件。')
    return {'content': '\n'.join(lines), 'status': 'partial' if incomplete else 'completed'}


def review_experiment_priority(evidence, session_id, question):
    """Compare a complete generated batch only for its verified design target."""
    from .admet_readback import _prediction
    from .contracts.target_request import analyze_target_request
    from .evidence_followup import accepted_generated_activity_evidence

    rows = candidate_property_rows(evidence, session_id)
    prior = analyze_target_request(evidence.get('query', '') if rows else '')
    requested = analyze_target_request(question)
    if (not rows or evidence.get('generation_scope_verified') is not True
            or prior.needs_clarification or requested.needs_clarification or prior.targets != requested.targets):
        return {'content': '请确认本批候选对应的唯一实验靶点。未重新计算。', 'status': 'not_calculated'}
    for row in rows:
        props = row.get('properties')
        if _safe_number(props.get('molecular_weight')) is None or _safe_number(props.get('logp')) is None:
            return {'content': '无法核对本批全部候选的性质记录，未重新计算。', 'status': 'not_calculated'}
    lines = ['现有证据不足以确定唯一优先候选。以下比较复用上一轮已核对的分子性质和 ADMET 记录：',
             '', '| 候选 SMILES | 分子量 (Da) | logP | DILI 分类预测 | hERG 分类预测 |',
             '|---|---:|---:|---:|---:|']
    for row in rows:
        props = row['properties']
        endpoints = _prediction(row).get('endpoints', {})
        values = []
        for name in ('DILI', 'hERG'):
            item = endpoints.get(name)
            value = (_safe_number(item.get('value')) if isinstance(item, dict)
                     and item.get('task_type') == 'classification' else None)
            values.append(f'{value:.4g}' if value is not None else '未返回')
        lines.append(f"| `{row['canonical_smiles']}` | {props['molecular_weight']:.2f} | "
                     f"{props['logp']:.3f} | {values[0]} | {values[1]} |")
    saved_activity = evidence.get('generated_activity_evidence')
    checked_activity = None
    if isinstance(saved_activity, dict) and saved_activity.get('session_id') == session_id:
        checked_activity = accepted_generated_activity_evidence(
            {'trace_id': saved_activity.get('trace_id'),
             'tool_result_sequence': saved_activity.get('observations')},
            evidence, evidence.get('query', ''), session_id)
    if checked_activity:
        activity_rows = {_canonical(row['smiles']): row
                         for row in checked_activity['observations'][0]['data']}
        lines.extend(['', '| 候选 SMILES | 预测 pIC50 | 活性概率 | 分类与回归 | 模型物种范围 |',
                      '|---|---:|---:|---|---|'])
        for row in rows:
            activity = activity_rows[row['canonical_smiles']]
            value, probability = activity.get('predicted_pIC50'), activity.get('activity_probability')
            value = f'{value:.4g}' if _safe_number(value) is not None else '未返回'
            probability = f'{probability:.4g}' if _safe_number(probability) is not None else '未返回'
            consistency = activity.get('classification_regression_consistent')
            label = '一致' if consistency is True else '不一致，需复核' if consistency is False else '未确定'
            scope = (activity.get('provenance') or {}).get('scope') or {}
            species = {'mixed': '混合物种', 'human': '人源'}.get(scope.get('species'), '未标明')
            lines.append(f"| `{row['canonical_smiles']}` | {value} | {probability} | {label} | {species} |")
        lines.append('活性与 ADMET 均为模型预测；分类与回归不一致的结果需复核，'
                     '混合物种模型不能视为人源特异预测。')
    else:
        lines.append('本次未复核上一轮活性预测，不能据此排序。')
    lines.append('需结合模型适用域、项目筛选标准及靶点活性、选择性和安全性实验；'
                 '预测值不是实验结论，未重新运行工具。')
    return {'content': '\n'.join(lines), 'status': 'partial'}


def review_ranking_evidence(rows):
    """Show the original rank and gaps without creating new weights or renumbering."""
    missing_admet = False
    lines = ["候选证据复核", "", "本次只复用当前会话已接受的性质、ADMET 和原排名；未重新生成分子或调用预测工具。", "",
             "| 候选 | 分子性质 | ADMET | 原排名 |", "|---|---|---|---:|"]
    for index, row in enumerate(rows, 1):
        props = row.get("properties")
        prop_text = (f"MW {props['molecular_weight']:.2f}；logP {props['logp']:.3f}"
                     if props else "缺失")
        admet = row.get("admet")
        risk, total = admet.get('risk_count'), admet.get('total_endpoints')
        if (_safe_number(risk) is None or _safe_number(total) is None or not 0 <= risk <= total or total == 0):
            missing_admet = True
            admet_text = '缺失'
        else:
            admet_text = f'风险筛查命中 {risk:.0f} 项（筛查分类端点 {total:.0f} 项）'
        rank = row.get("baseline_rank", "未记录")
        lines.append(f"| 候选 {index} `{row['canonical_smiles']}` | {prop_text} | {admet_text} | {rank} |")
    if missing_admet:
        lines.extend(["", "本批的 ADMET 证据不完整，暂时保留原排名。缺失数据不能当作低风险或零分。"])
    else:
        lines.extend(["", "本批均有 ADMET 汇总。若需重排，请指定权重或优先标准。本次保留原排名。"])
    return {"content": "\n".join(lines), "status": "partial"}
