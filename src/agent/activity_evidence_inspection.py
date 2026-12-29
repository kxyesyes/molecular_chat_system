"""Render accepted activity observations and guard unresolved read-only requests."""
import re

from .contracts.displayed_row import displayed_row_position


_SMILES = r'[A-Za-z0-9@+\-\[\]().=#\\/:%*]+'
ACTIVITY_EXPLANATION = re.compile(r'(?:请\s*)?(?:为什么|为何|解释)|(?:please\s+)?\b(?:why|explain)\b', re.I)
_NO_RECALCULATE = re.compile(
    r'(?:请\s*)?(?:不要|不用|无需|不必)(?:再|重新)?(?:计算|重算|预测|运行科学工具)|'
    r'(?:please\s+)?(?:do\s+not|don[’\x27]t)\s+(?:recalculate|recompute|rerun(?:\s+(?:tools|predictions|calculations))?)|'
    r'without\s+(?:recalculating|recomputing|rerunning(?:\s+tools)?)', re.I)
_ACTIVITY_FIELDS = re.compile(
    r'活性|pIC50|分类|回归|一致性|排除|模型来源|'
    r'\b(?:activity|excluded|exclusion|classification|regression|consistency)\b|model\s+provenance', re.I)


def batch_reply_position(query, current, *, choices=()):
    if query.strip() in choices:
        return choices.index(query.strip()) + 1
    return displayed_row_position(query, current, count=len(choices) if choices else None)


def literal_activity_selection(query, batch):
    """Resolve only a literal reply against the displayed batch."""
    if not isinstance(query, str) or not batch:
        return None
    current = batch.get('activity_position')
    brief = batch.get('activity_brief', False)
    choices = batch.get('activity_display_order', ()) if current is not None or brief else ()
    position = batch_reply_position(query, current, choices=choices)
    if brief and current is None and position is None and re.fullmatch(_SMILES, query.strip()):
        from .evidence_followup import _canonical
        smiles = _canonical(query.strip())
        if smiles:
            position = next((i for i, choice in enumerate(choices, 1) if _canonical(choice) == smiles), None)
            if position is None:
                return {'selectors': (smiles,), 'all': False, 'brief': True}
    if position is not None:
        return {'selectors': (), 'all': False, 'positions': (position,), 'brief': brief}
    return None


def rerun_prohibited(query):
    from .contracts.consultation_request import mentions_assay_concentration
    # A supplied measurement is a separate source. Prohibiting a prediction
    # does not prevent Pi from converting that measurement locally.
    return bool(_NO_RECALCULATE.search(query)) and not mentions_assay_concentration(query)


def requires_activity_evidence(query):
    """An unbound historical explanation or prohibited rerun cannot authorize prediction."""
    if not isinstance(query, str):
        return False
    prohibited = rerun_prohibited(query)
    clauses = [part.strip() for part in re.split(r'[，,；;。!?！？\n]|\.(?=\s|$)', query)
               if part.strip()]
    for clause in clauses:
        positive = _NO_RECALCULATE.split(clause, maxsplit=1)[0].strip()
        if not _ACTIVITY_FIELDS.search(positive):
            continue
        if prohibited:
            return True
        if ACTIVITY_EXPLANATION.match(positive) and re.search(
                r'上一轮|上次|刚才|上述|\b(?:previous|last)\b', positive, re.I):
            return True
    return False


def valid_inspection_evidence(evidence):
    """Check row/domain integrity before display or retaining view authority."""
    from src.agent.tooling.activity_contract import ActivityRawOutput

    try:
        observation = evidence['observations'][0]
        for row in observation['data']:
            # Failed rows can legitimately lack model provenance, but malformed
            # containers must not crash display or acquire retained authority.
            provenance = row.get('provenance')
            if provenance is not None:
                if not isinstance(provenance, dict):
                    raise ValueError('invalid row provenance')
                models = provenance.get('models')
                if models is not None and (not isinstance(models, dict) or any(
                        models.get(task) is not None and not isinstance(models[task], dict)
                        for task in ('classification', 'regression'))):
                    raise ValueError('invalid row models')
        # A historical quality flag is not a substitute for the current domain
        # contract. Validate a view only; never serialize normalized values back.
        # The detached legacy envelope has already passed source/quality binding
        # in accepted_activity_evidence. Its reduced provenance is not a raw
        # ToolProvenance schema; validate row model provenance and stages here.
        ActivityRawOutput.model_validate({key: observation[key] for key in
            ('tool_name', 'success', 'status', 'data', 'error', 'quality', 'warnings')})
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
        return False
    return True


def inspection_answer(evidence, selection, *, order=None, reasons=None):
    """Render immutable original rows, including excluded/partial predictions."""
    from .evidence_followup import _canonical, _cell, _exclusion
    from src.activity.family_contract import LABEL_THRESHOLD, PROBABILITY_THRESHOLD

    if not valid_inspection_evidence(evidence):
        return {'final_answer': '上一轮活性记录未通过完整性复核，无法安全解读原始预测；未重新计算，也未沿用该证据。',
                'status': 'not_calculated', 'success': False}
    observation = evidence['observations'][0]
    selectors = selection['selectors']
    canonical = [_canonical(value) for value in selectors]
    if any(value is None or value not in evidence['smiles'] for value in canonical):
        names = '、'.join(f'`{_cell(value)}`' for value in selectors)
        return {'final_answer': f'缺少所选分子 {names} 在上一轮中的可对应活性证据；未改用其他候选，也未重新计算。',
                'status': 'not_calculated', 'success': False,
                **({'activity_evidence': evidence} if selection.get('brief') else {})}
    selected = set(canonical) if canonical and not selection['all'] else set(evidence['smiles'])
    rows = [row for row in observation['data'] if _canonical(row['smiles']) in selected]
    if order:
        by_smiles = {_canonical(row['smiles']): row for row in rows}
        rows = [by_smiles[smi] for smi in order if smi in by_smiles]
    if selection.get('brief'):
        if len(rows) != 1:
            return {'final_answer': '请指定要解释的分子序号或 SMILES。', 'status': 'not_calculated',
                    'success': False, 'activity_evidence': evidence}
        row, = rows
        consistent = row.get('classification_regression_consistent')
        probability, value = row.get('activity_probability'), row.get('predicted_pIC50')
        complete = all(item is not None for item in (consistent, row.get('activity_class'), probability, value))
        reason = _exclusion(row)
        if complete:
            assessment = '标签一致' if consistent else '标签不一致，需复核'
            explanation = (f"分类模型给出{_cell(row['activity_class'])}（活性概率 {probability:.4g}），"
                           f"回归模型预测 pIC50 为 {value:.4g}，按模型阈值两者{assessment}")
        elif probability is not None:
            explanation = (f"分类模型给出{_cell(row['activity_class'])}（活性概率 {probability:.4g}），"
                           "回归预测 pIC50 缺失，无法判断两者是否一致")
        else:
            explanation = '分类和回归都缺少可核对的预测值，无法判断两者是否一致'
        if complete and reason and consistent is not False:
            explanation += '，' + reason
        partial = not complete or reason is not None
        return {'final_answer': f"对于 `{_cell(row['smiles'])}` 对 {_cell(row['requested_target'])} 的预测，{explanation}。",
                'status': 'partial' if partial else 'completed', 'success': not partial, 'activity_evidence': evidence}
    lines = ['活性结果解读（复用上一轮证据）', '',
             '仅查看已验证的原始记录，未重新运行科学工具。模型预测非实验结论；需复核的值不能作为已确认活性。']
    summary_lines = ['活性预测解读', '', '复用已有模型预测，非实验测量；未重新计算。']
    partial = observation['status'] == 'partial'
    for row in rows:
        reason = reasons.get(_canonical(row['smiles'])) if reasons is not None else _exclusion(row)
        partial = partial or reason is not None
        consistency = row.get('classification_regression_consistent')
        lines.extend(['', f"候选 `{_cell(row['smiles'])}` · 靶点 `{_cell(row.get('requested_target'))}`",
                      '', '| 原始字段 | 记录值 |', '|---|---|'])
        summary_lines.extend(['', f"候选 `{_cell(row['smiles'])}` · 靶点 `{_cell(row.get('requested_target'))}`",
                              '', '| 指标 | 结果 |', '|---|---|'])
        fields = [('活性概率', row.get('activity_probability')),
                  ('预测 pIC50', row.get('predicted_pIC50')),
                  ('活性分类', row.get('activity_class')),
                  ('分类与回归一致性', '不一致（false）' if consistency is False else
                   '一致（true）' if consistency is True else '未确定'),
                  ('记录状态', row.get('status'))]
        for label, value in fields:
            lines.append(f"| {label} | {_cell(value) if value is not None else '不可用'} |")
            displayed = value
            if label in {'活性概率', '预测 pIC50'} and value is not None and not selection.get('raw_values'):
                displayed = format(value, '.4g')
            elif label == '分类与回归一致性':
                displayed = '不一致' if consistency is False else '一致' if consistency is True else '未确定'
            elif label == '记录状态':
                displayed = {'passed': '已完成', 'partial': '部分完成', 'failed': '失败',
                             'unavailable': '不可用'}.get(value, '未确定')
            summary_lines.append(f"| {label} | {_cell(displayed) if displayed is not None else '不可用'} |")
        scope = (row.get('provenance') or {}).get('scope')
        species = scope.get('species') if isinstance(scope, dict) else None
        species_name = {'mixed': '混合物种', 'human': '人源', 'mouse': '小鼠',
                        'rat': '大鼠', 'dog': '犬', 'pig': '猪'}.get(species, '未标明') if isinstance(species, str) else '未标明'
        summary_lines.append(f'模型物种范围：{species_name}'
                             + ('；不能视为人源特异预测。' if species == 'mixed' else '。'))
        lines.append('排除原因：' + reason + '。原始预测保留。' if reason else
                     '该候选未因一致性检查被排除；本次仅查看结果，不重新排序。')
        summary_lines.append(lines[-1])
        if (row.get('label_threshold') == LABEL_THRESHOLD
                and row.get('probability_threshold') == PROBABILITY_THRESHOLD):
            lines.append(f'本模型契约：分类概率阈值为 {PROBABILITY_THRESHOLD}，'
                         f'回归 pIC50 的活性标签阈值为 {LABEL_THRESHOLD}。'
                         '分类与回归分别预测；不一致表示两者给出的活性标签不同，'
                         '需要复核模型适用范围并用实验验证，不能据此确认实验活性或选择其中一个值当作真值。')
        else:
            partial = True
            lines.append('来源未提供本功能支持的阈值契约，不能进一步解释一致性；未补造阈值。')
        summary_lines.append(lines[-1].removeprefix('本模型契约：'))
        models = (row.get('provenance') or {}).get('models', {})
        for task, label in (('classification', '分类模型'), ('regression', '回归模型')):
            model = models.get(task, {}) if isinstance(models, dict) else {}
            model_id = model.get('model_id') if isinstance(model, dict) else None
            if model_id is not None:
                lines.append(f'{label}：`{_cell(model_id)}`。')
    # Model identifiers remain in the full audit view, not the result body.
    summary = '\n'.join(summary_lines)
    lines.extend(['', f"来源：trace `{_cell(evidence['trace_id'])}`；"
                  f"证据 `{_cell(observation['quality']['evidence_id'])}`。"])
    content = '\n'.join(lines)
    return {'final_answer': content, 'summary_answer': summary,
            'status': 'partial' if partial else 'completed', 'partial': partial,
            'success': not partial, 'activity_evidence': evidence}
