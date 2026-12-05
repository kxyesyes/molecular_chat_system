"""Bind ADMET read operations to accepted rows in their original display order."""
from __future__ import annotations

import math
import re
from decimal import Decimal
from itertools import groupby


_ENDPOINT = re.compile(r'[A-Za-z0-9_-]{1,100}')
_NUMBER = r'[+−-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?'
_NUMBER_IN_TEXT = re.compile(r'(?<![A-Za-z0-9_.+−-])' + _NUMBER + r'(?![A-Za-z0-9_]|\.[0-9])')
_MODEL_SOURCE = re.compile(r'版本|来源|出处|模型(?:名|信息)|(?:哪[个种一款]*|什么)模型|'
                           r'\b(?:version|provenance|source|model name|(?:which|what) model)\b', re.I)
PAIR_DIFFERENCES = ('subtract', 'absolute_difference')
PRIORITY_READS = ('assess_priority', 'assess_priority_basis')
ASSESSMENTS = ('assess_outcome', *PRIORITY_READS)
READ_FIELDS = ('value', 'compare', 'explain', *PAIR_DIFFERENCES, *ASSESSMENTS, 'threshold', 'unavailable')
ENDPOINT_ALIASES = {'herg': 'hERG', 'dili': 'DILI', 'bbb': 'BBB_Martins', '水溶解度': 'Solubility_AqSolDB',
                    '溶解度': 'Solubility_AqSolDB', '水溶性': 'Solubility_AqSolDB',
                    'solubility': 'Solubility_AqSolDB', 'aqueous solubility': 'Solubility_AqSolDB',
                    '肝毒性': 'DILI', '肝损伤': 'DILI', '半衰期': 'Half_Life_Obach'}
READ_INSTRUCTION = (
    'For a simple ADMET read, return finish/chat with text containing only '
    '{"source":"admet","field":"...","positions":[],"endpoints":[],'
    '"scope":"existing","remaining":""}. Return the matching field, exact endpoint IDs and '
    '1-based positions in the requested table display order; the server supplies the values. '
    'For a pair difference, positions may be [] when no display order is specified and the pair is uniquely '
    'identified by the arithmetic roles or by the only two rows. '
    'Choose the field from the current question: value for numbers, explain for meanings, '
    'compare for extrema or ordering, absolute_difference for how far apart two scores are. '
    'Use unavailable to report which predictions could not be used. Leave endpoints empty to inspect '
    'all entries of each selected row; include endpoint IDs only for a question restricted to those endpoints. '
    'A question asking what decision the evidence supports is an ADMET read, even if every value is known. '
    'Use threshold for the recorded screening cutoff or whether the score crossed it. This includes the score. '
    'If asked what a hit establishes, include_explanation must be true. '
    'Do not select a cutoff, precompute the decision or infer clinical outcomes. '
    'For whether these predictions establish an actual outcome, choose assess_outcome and add judgment, '
    'a short verbatim phrase from the question naming that outcome. For a requested candidate order '
    'choose assess_priority. Choose assess_priority_basis only if the user just wants to know whether '
    'the predictions suffice to prioritize candidates. Use all intended endpoint IDs in priority order '
    'and add directions in the same order ("higher" or "lower" only for an expressed preference, '
    '"unspecified" otherwise). If the user limits the basis of the judgment to one endpoint, use only it. '
    'Never add a desirable endpoint as if the user had requested it. Do not propose scores or conclusions. '
    'For each endpoint described indirectly, include endpoint_refs, an object mapping its ID to the '
    'verbatim words naming that criterion. An outcome being judged is not an extra requested predictor. '
    'For a complete numerical ranking use compare with directions in endpoint order: lower for ascending '
    'and higher for descending. Include every requested row using original positions, never pre-sort them. '
    'Keeping original row numbers is part of this same operation; leave remaining empty. '
    'Ordering alone never asks for subtraction. If the user wants the gap as well as the winner, '
    'choose a difference field: it already returns the winner. For a numeric read that also asks '
    'for interpretation, meaning or causes, add include_explanation:true. Do not drop either request. '
    'Only if asked for the producing model or version, include model_source_ref quoting that request verbatim. '
    'For a user-quoted score include number_refs with {literal,position,endpoint} for each cited cell. '
    'Copy the signed numeric token verbatim as a JSON string and use the original row number and exact endpoint ID. '
    'Account for every decimal or scientific-notation token in the read request: '
    'use {literal,role:"context"} for a hypothetical value or other number not presented as a recorded score. '
    'Omit row numbers and tokens marked % or ％. Other stated rates belong to context. '
    'For signed change, choose subtract and add two named integer row references to this JSON: '
    'minuend (the value from which another is taken, the final value for a change) and '
    'subtrahend (the amount taken away, the starting value for a change). '
    'The server calculates minuend minus subtrahend. Assign the roles by meaning independently of '
    'which row is mentioned or displayed first. Leave uncertain roles null. Each endpoint in this read '
    'uses the same two roles; leave them null if the requested directions differ across endpoints. '
    'Use focus to resolve omitted subjects and endpoints. previous_operation is historical: reuse it only '
    'when the current question also omits the action. An explicit new request replaces that operation. '
    'For value, explain and unavailable reads of multiple candidates, preserve explicit row numbers and SMILES. '
    'If the user selects by relative position or asks for all rows, include row_ref with the exact '
    'subject phrase from this question in quote and selector first, last, middle, or all. '
    'Listing several endpoints does not select any row. Use positions=[] and omit row_ref when no row is specified. '
    'Leave ambiguous singular references empty. Never turn a rerun or a new molecule into a read.')


def whole_table_sort(query, table):
    """Bind a complete single-column sort; leave filters and other operations to the planner."""
    directions = re.findall(r'升序|从低到高|从小到大|降序|从高到低|从大到小', query)
    if len(directions) != 1 or not re.search(r'(?:所有|全部)(?:候选|分子|行)', query):
        return None
    columns = {key.casefold(): key for key in table['endpoints']}
    names = {**{alias: key for alias, key in ENDPOINT_ALIASES.items() if key.casefold() in columns}, **columns}
    pattern = re.compile('|'.join(re.escape(key) for key in sorted(names, key=len, reverse=True)), re.I)
    found = {names[name.casefold()] for name in pattern.findall(query)}
    if len(found) != 1:
        return None
    rest = pattern.sub('', query).replace(directions[0], '')
    rest = re.sub(r'(?:只|仅)(?:列出?|显示|给出?|要)\s*(?:数值|原值|数表)|'
                  r'现在|本批|所有|全部|候选|分子|行|按|把|请|的|分数|数值|完整|排序|排列|列出|'
                  r'也?保留原(?:始)?编号|[，,。！？!?、\s]', '', rest)
    if rest:
        return None
    return dict(source='admet', field='compare', positions=[], endpoints=list(found), scope='existing',
                directions=['lower' if directions[0] in ('升序', '从低到高', '从小到大') else 'higher'], remaining='')


def _valid_number_ref(ref):
    return (isinstance(ref, dict) and isinstance(ref.get('literal'), str) and len(ref['literal']) <= 48
            and _NUMBER_IN_TEXT.fullmatch(ref['literal']) is not None
            and (set(ref) == {'literal', 'role'} and ref['role'] == 'context'
                 or set(ref) == {'literal', 'position', 'endpoint'} and type(ref['position']) is int
                 and isinstance(ref['endpoint'], str) and _ENDPOINT.fullmatch(ref['endpoint']) is not None))


def quoted_scores(query, refs):
    """Bind copied number tokens before checking them against the selected table cells."""
    from src.agent.contracts.displayed_row import without_displayed_row_references
    query = without_displayed_row_references(query)
    tokens = {m[0] for m in _NUMBER_IN_TEXT.finditer(query)
              if not query[m.end():].lstrip().startswith(('%', '％'))}
    quotes = {}
    covered = set()
    for ref in refs:
        literal = ref['literal']
        if literal not in tokens:
            raise ValueError('请按原问题核对所引数字，百分比与模型分数需要区分。')
        covered.add(literal)
        if 'position' in ref:
            cell = (ref['position'], ref['endpoint'])
            value = Decimal(literal.replace('−', '-'))
            if cell in quotes and quotes[cell] != value:
                raise ValueError('同一候选端点对应多个不同的引用数值，请确认要核对哪一个。')
            quotes[cell] = value
    if any('.' in token or 'e' in token.lower() for token in tokens - covered):
        raise ValueError('请确认问题中的数值对应哪一行、哪个端点，或说明它是另设的条件。')
    return quotes


def valid_admet_read(read):
    if 'row_ref' in read:
        ref = read['row_ref']
        if (read.get('field') not in ('value', 'explain', 'unavailable') or not isinstance(ref, dict) or set(ref) != {'quote', 'selector'}
                or not isinstance(ref['quote'], str) or not 0 < len(ref['quote'].strip()) <= 180
                or ref['selector'] not in ('first', 'last', 'middle', 'all')):
            return False
    return (set(read) - {'minuend', 'subtrahend', 'include_explanation', 'model_source_ref', 'judgment', 'directions', 'endpoint_refs', 'number_refs', 'row_ref'}
            == {'source', 'field', 'positions', 'endpoints', 'scope', 'remaining'}
            and read['source'] == 'admet' and read['field'] in READ_FIELDS
            and ('number_refs' not in read or isinstance(read['number_refs'], list)
                 and all(_valid_number_ref(ref) for ref in read['number_refs']))
            and ('judgment' not in read or read['field'] == 'assess_outcome'
                 and isinstance(read['judgment'], str) and 0 < len(read['judgment']) <= 180)
            and ('directions' not in read or read['field'] in ('compare', *PRIORITY_READS)
                 and isinstance(read['directions'], list) and isinstance(read['endpoints'], list)
                 and len(read['directions']) == len(read['endpoints'])
                 and all(d in ('higher', 'lower', 'unspecified') for d in read['directions']))
            and all(read.get(role) is None or type(read[role]) is int for role in ('minuend', 'subtrahend'))
            and type(read.get('include_explanation', False)) is bool
            and ('model_source_ref' not in read or isinstance(read['model_source_ref'], str)
                 and 0 < len(read['model_source_ref'].strip()) <= 180)
            and read['scope'] in ('current', 'existing') and isinstance(read['remaining'], str)
            and isinstance(read['positions'], list) and all(type(i) is int for i in read['positions'])
            and isinstance(read['endpoints'], list)
            and all(isinstance(key, str) and _ENDPOINT.fullmatch(key) for key in read['endpoints'])
            and ('endpoint_refs' not in read or isinstance(read['endpoint_refs'], dict) and all(
                key in read['endpoints'] and isinstance(term, str) and 0 < len(term.strip()) <= 180
                for key, term in read['endpoint_refs'].items())))


def requests_model_source(reference, positive_query):
    return bool(reference and reference in positive_query and _MODEL_SOURCE.search(reference))


_KNOWN = {
    'BBB_Martins': ('classification', '血脑屏障通透性', '-'),
    'Bioavailability_Ma': ('classification', '口服生物利用度', '-'),
    'DILI': ('classification', '药物性肝损伤', '-'),
    'hERG': ('classification', 'hERG 通道阻断', '-'),
    'Solubility_AqSolDB': ('regression', '水溶解度', 'log(mol/L)'),
    'Half_Life_Obach': ('regression', '半衰期', 'hr'),
}

_CLASSIFICATION_LIMITS = {
    'BBB_Martins': '实测通透率和人体脑暴露需要独立实验验证。这条记录未提供该分子的模型适用域评估。',
    'Bioavailability_Ma': '口服生物利用度百分比需要药代实验测定，不能用该分类分数换算。',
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
        endpoints.update(prediction.get('missing_endpoints', []))
        if isinstance(prediction.get('dili_risk'), dict):
            endpoints.add('DILI')
    if not endpoints and not any(isinstance(_prediction(row).get('invalid_endpoints'), list) for row in rows):
        return None
    saved = evidence.get('read_focus', {})
    return {'rows': [{'position': i, 'smiles': row['canonical_smiles']} for i, row in enumerate(rows, 1)],
            'endpoints': sorted(endpoints), 'focus': {k: saved[k] for k in ('positions', 'endpoints') if k in saved},
            'previous_operation': {k: saved[k] for k in ('field', 'minuend', 'subtrahend') if k in saved}}


def bind_admet_endpoints(catalog, proposed, query, positive, refs, judgment, directions):
    """Bind criteria to the requested evidence, separately from the outcome it might support."""
    names = {**ENDPOINT_ALIASES, **{key.casefold(): key for key in catalog}}
    proposed = [names.get(key.casefold(), key) for key in proposed]
    refs = {names.get(key.casefold(), key): term for key, term in refs.items()}
    pattern = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    matcher = re.compile(r'(?<![A-Za-z0-9_])(?:' + pattern + r')(?![A-Za-z0-9_])', re.I)
    basis = positive.replace(judgment, '') if judgment else positive
    explicit = [names[m[0].casefold()] for m in matcher.finditer(basis)]
    excluded = {names[m[0].casefold()] for m in matcher.finditer(query)} - set(explicit)
    overlap = set(explicit).intersection(proposed)
    bound, unresolved = [], []
    for key in proposed:
        if key in excluded:
            continue
        term = refs.get(key)
        if term and term not in basis:
            if not (term in query and (term not in positive or judgment and term in judgment)):
                unresolved.append(key)
        elif term and matcher.fullmatch(term) and names[term.casefold()] != key:
            unresolved.append(key)
        elif not term and explicit and key not in explicit:
            if overlap:
                unresolved.append(key)
        else:
            bound.append(key)
    # Preserve the user's column order when every field was named directly.
    # Directional priorities and judgments keep the order of their bound criteria.
    fields = explicit if not directions and not judgment and set(bound) <= set(explicit) else [*bound, *explicit]
    selected = list(dict.fromkeys(fields))
    return selected, unresolved, directions if selected == proposed else None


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


def default_pair_order(operation, row_count, minuend, subtrahend, referenced_rows=()):
    """With no requested display order, show a uniquely bound pair in original table order."""
    if operation == 'subtract' and type(minuend) is int and type(subtrahend) is int:
        return sorted((minuend, subtrahend))
    if operation == 'absolute_difference':
        selected = sorted(set(referenced_rows))
        if len(selected) == 2:
            return selected
        if row_count == 2:
            return [1, 2]
    return []


def read_admet_evidence(evidence, session_id, *, operation, endpoints, positions, minuend=None, subtrahend=None,
                        include_explanation=False, quoted_values=None, full_precision=False, values_only=False,
                        judgment=None, directions=None, include_model_source=False):
    """Render trusted endpoint values. Arguments describe what to read; they carry no measurements."""
    rows = _rows(evidence, session_id)
    if not rows or not any(_prediction(row) for row in rows):
        return {'content': '无法核对本轮候选的 ADMET 预测记录。', 'status': 'not_calculated'}
    if (operation not in READ_FIELDS or not isinstance(endpoints, list) or (not endpoints and operation != 'unavailable')
            or any(not isinstance(key, str) or not _ENDPOINT.fullmatch(key) for key in endpoints)):
        return {'content': '请指定要查看的 ADMET 端点。', 'status': 'needs_clarification'}
    if positions == []:
        positions = default_pair_order(operation, len(rows), minuend, subtrahend)
    if not isinstance(positions, list) or any(type(i) is not int or not 1 <= i <= len(rows) for i in positions):
        return {'content': f'本批有 {len(rows)} 个候选，请核对编号。', 'status': 'needs_clarification'}
    if operation in PAIR_DIFFERENCES and (len(positions) != 2 or positions[0] == positions[1]):
        return {'content': '请指定求差的两个不同候选及其顺序。', 'status': 'needs_clarification'}
    if operation == 'subtract' and (type(minuend) is not int or type(subtrahend) is not int
                                    or {minuend, subtrahend} != set(positions)):
        return {'content': '请说明从哪个候选的值中减去哪一个。', 'status': 'needs_clarification'}
    if not positions and len(rows) > 1 and operation not in ('compare', *ASSESSMENTS):
        return {'content': '想查看本批的哪个候选？请提供编号或结构。', 'status': 'needs_clarification'}
    positions = list(dict.fromkeys(positions or range(1, len(rows) + 1)))
    if operation == 'value' and not any(_prediction(rows[i - 1]) for i in positions):
        return {'content': '所选候选没有可核对的 ADMET 预测记录。', 'status': 'not_calculated'}
    if quoted_values and any(i not in positions or key not in endpoints for i, key in quoted_values):
        return {'content': '引用的数值与当前指定的候选或端点不对应，请核对。', 'status': 'needs_clarification'}
    if operation in ('compare', *PRIORITY_READS) and len(positions) < 2:
        return {'content': '比较需要至少两个候选。', 'status': 'needs_clarification'}

    if operation == 'unavailable':
        reports, verified = [], 0
        for position in positions:
            row = rows[position - 1]
            prediction = _prediction(row)
            invalid = prediction.get('invalid_endpoints')
            details = prediction.get('endpoints', {})
            messages = []
            if not isinstance(invalid, list):
                messages.append('记录缺少不可用端点明细。')
                invalid = []
            else:
                verified += 1
            keys = endpoints or dict.fromkeys([*invalid, *prediction.get('missing_endpoints', []), *details])
            for key in keys:
                if key in invalid:
                    messages.append(f'{key}：模型输出超出物理范围。')
                elif _endpoint_value(key, details.get(key)) is None:
                    messages.append(f'{key}：未返回可核对的预测值。')
                elif endpoints:
                    messages.append(f'{key}：有可核对的预测值。')
            reports.append(f"候选 {position} `{row['canonical_smiles']}`：" + (' '.join(messages) or '未记录不可用端点。'))
        status = 'completed' if verified == len(positions) else 'partial' if verified else 'not_calculated'
        return {'content': '\n\n'.join(reports), 'status': status, 'reused_evidence': evidence}

    lines, missing = [], False
    confirmed_missing = 0
    scores = {key: [] for key in endpoints}
    explanations = {}
    explain = operation == 'explain' or include_explanation
    row_blocks = {}
    for i in positions:
        row = rows[i - 1]
        subject = row['canonical_smiles']
        prediction = _prediction(row)
        version = prediction.get('model_version')
        start = len(lines)
        lines.append(f'候选 {i} `{subject}`')
        if include_model_source:
            lines.append(f'预测模型：ADMET-AI {version}。' if version else '记录中缺少模型版本。')
        for key, values in scores.items():
            detail = prediction.get('endpoints', {}).get(key)
            if (operation == 'threshold' and detail is None and key == 'DILI'
                    and isinstance(prediction.get('dili_risk'), dict)):
                # Older accepted reports kept this classification in a dedicated record.
                detail = {**prediction['dili_risk'], 'task_type': 'classification', 'unit': '-'}
            value = _endpoint_value(key, detail)
            if key in prediction.get('invalid_endpoints', []):
                lines.append(f'{key} 的模型输出超出物理范围，预测不可用。')
                missing = True
            elif value is None:
                lines.append(f'{key} 未返回可核对的预测值。')
                # A summary-only receipt does not say which endpoints were calculated.
                if isinstance(prediction.get('endpoints'), dict):
                    confirmed_missing += 1
                missing = True
            else:
                kind, unit = detail['task_type'], detail['unit']
                quote = (quoted_values or {}).get((i, key))
                display = str(value) if full_precision or operation == 'threshold' or quote is not None else format(value, '.8g')
                if quote is not None and quote not in (Decimal(str(value)), Decimal(format(value, '.4g')),
                                                        Decimal(format(value, '.8g'))):
                    lines.append(f'{key} 的引用数值与记录值 {display} 不一致。')
                    missing = True
                else:
                    values.append((value, subject, (kind, unit, version)))
                    label = '分类预测' if kind == 'classification' else '回归预测'
                    suffix = f' {unit}' if unit != '-' else ''
                    lines.append(f'{key}（{label}）为 {display}{suffix}。')
                    if quote is not None and quote != Decimal(str(value)):
                        lines.append(f'引用值 {quote} 与舍入后的显示值一致。')
                    if operation == 'threshold':
                        threshold, hit = detail.get('threshold'), detail.get('hit')
                        if (kind == 'classification' and type(threshold) in (int, float)
                                and 0 <= threshold <= 1 and type(hit) is bool and hit == (value >= threshold)):
                            state = '命中' if hit else '未命中'
                            lines.append(f'记录的筛查阈值为 {threshold}，{state}阈值。')
                        else:
                            lines.append('没有可核对的筛查阈值或命中记录，无法判断是否过线。')
                            missing = True
                if explain:
                    name = _KNOWN.get(key, (None, key, None))[1]
                    if kind == 'classification':
                        explanations[key] = f'{name}的分类分数是模型输出。' + _CLASSIFICATION_LIMITS.get(key, '')
                        explanations['calibration'] = '该端点记录未提供概率校准证据，不能由此推断人体事件发生概率。'
                    else:
                        explanations[key] = f'{name}的回归值是模型对该端点的数值估计，实验测量需要单独核实。'
        if operation == 'compare' and directions and len(endpoints) == 1:
            row_blocks[i] = lines[start:]
    if operation not in ('explain', 'assess_outcome', 'threshold') and len(positions) > 1:
        for index, (key, values) in enumerate(scores.items()):
            sort_direction = directions[index] if operation == 'compare' and directions else None
            if values_only and operation not in (*PAIR_DIFFERENCES, *PRIORITY_READS) and sort_direction not in ('lower', 'higher'):
                continue
            if len(values) != len(positions):
                continue
            if len({item[2] for item in values}) > 1 or any(not item[2][2] for item in values):
                lines.append(f'{key} 的任务、单位或模型版本不同，无法直接比较。')
                missing = True
                continue
            if sort_direction in ('lower', 'higher'):
                descending = sort_direction == 'higher'
                ranked = sorted(zip(positions, values), key=lambda entry: (
                    -entry[1][0] if descending else entry[1][0], entry[0]))
                heading = f'{key} 按数值{"降序" if descending else "升序"}排序'
                if row_blocks:
                    lines = [heading, *(line for position, _ in ranked for line in row_blocks[position])]
                else:
                    labels = '、'.join(f'候选 {position} `{subject}`' for position, (_, subject, _) in ranked)
                    lines.append(f'{heading}：{labels}。')
                continue
            if operation in PAIR_DIFFERENCES:
                numbers = {position: Decimal(str(item[0])) for position, item in zip(positions, values)}
                if operation == 'subtract':
                    label = f'记录值差（第 {minuend} 项 − 第 {subtrahend} 项）'
                    delta = numbers[minuend] - numbers[subtrahend]
                else:
                    label = '记录值的绝对差'
                    delta = abs(numbers[positions[0]] - numbers[positions[1]])
                unit = values[0][2][1]
                suffix = f' {unit}' if unit not in ('-', 'probability') else ''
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
    if operation == 'threshold' and include_explanation:
        lines.append('筛查结果不能证明该分子在实验或临床中会或不会产生所问的效应。')
    if include_explanation and explanations and len(positions) > 1:
        lines.append('单凭这些预测值无法确定候选差异的成因或分子机制。')
    if operation == 'assess_outcome':
        lines.append(f'不能仅凭这些 ADMET 预测判定“{judgment}”。'
                     '当前表缺少针对所问结局的实测数据和候选间的直接比较。')
    elif operation in PRIORITY_READS:
        if missing:
            lines.append('当前证据不足以排定验证先后，需补齐各候选可直接比较的优先指标。')
        elif (not directions or len(directions) != len(endpoints)
              or any(d not in ('higher', 'lower') for d in directions)):
            missing = operation == 'assess_priority'
            lines.append('这些预测可以支持初筛比较。要定出唯一顺序，还需明确各指标希望更高还是更低的方向；'
                         '要确认实际优劣，则缺少同条件下的实测数据。')
        else:
            criteria = '，再按'.join(f'{key} ' + ('从高到低' if direction == 'higher' else '从低到高')
                                    for key, direction in zip(endpoints, directions))
            keys = [tuple(-scores[key][i][0] if direction == 'higher' else scores[key][i][0]
                          for key, direction in zip(endpoints, directions)) for i in range(len(positions))]
            grouped = groupby(sorted(range(len(positions)), key=keys.__getitem__), key=keys.__getitem__)
            order = [' 并列 '.join(f'候选 {positions[i]} {rows[positions[i] - 1]["canonical_smiles"]}'
                                 for i in tied) for _, tied in grouped]
            lines.append(f'若按{criteria}，模型指标支持的初筛顺序为 ' + ' → '.join(order)
                         + '。实际表现还需实测验证。')
    status = 'partial' if missing else 'completed'
    if operation == 'value' and confirmed_missing == len(positions) * len(endpoints):
        status = 'not_calculated'
    return {'content': '\n'.join(lines), 'status': status, 'reused_evidence': evidence}
