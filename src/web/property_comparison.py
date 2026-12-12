"""Bounded, socket-local descriptor context; never infer numbers from prose.

Single-molecule and batch follow-ups use verified records from the prior turn.
"""
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass

from src.agent.planning.request_parsing import positive_intent_text, restricted_properties
from src.agent.property_constraints import LIPINSKI_LIMITS, finite_number, lipinski_checks, recorded_descriptor_cells
from src.agent.utils.validators import InputValidator
from src.agent.contracts.displayed_row import ORDINAL, descriptor_positions, displayed_row_position


def _pure_property_operation(query, smiles):
    """Recognize a complete positive descriptor intent, not a keyword subset.

    Recovery is deliberately narrower than normal routing. Any extra action,
    negation, or unsupported prose needs a new explicit request from the user.
    """
    molecule = r"(?:SMILES\s*[:：]?\s*)?" + re.escape(smiles)
    field = (r"(?:分子性质|理化性质|基本性质|性质|分子量|logp|tpsa|hba|hbd|qed|mw|"
             r"molecular\s+weight|(?:molecular\s+)?properties)")
    fields = field + r"(?:\s*(?:和|与|及|、|[,，]|and\b)\s*" + field + r")*"
    action = r"(?:计算|分析|评估|查看)"
    intent = (
        r"(?:请\s*)?(?:只|仅)?(?:"
        + action + r"\s*" + molecule + r"\s*(?:的)?\s*" + fields
        + r"|(?:对|为)\s*" + molecule + r"\s*" + action + r"\s*" + fields + r")"
        + r"|(?:please\s+)?(?:calculate|compute|assess|analyze)\s+"
        + fields + r"\s+(?:for|of)\s+" + molecule
    )
    return re.fullmatch(r"\s*(?:" + intent + r")\s*[。.]?\s*", query, re.I) is not None


def _adjacent_molecule_label(query, smiles):
    """Bind a single name directly preceding the structure in a positive clause."""
    return _preceding_molecule_label(query.split(smiles, 1)[0])


def _preceding_molecule_label(prefix):
    prefix = re.sub(r'\s*[（(]\s*SMILES\s*[:：=]\s*$', '', prefix, flags=re.I)
    clause = re.split(r"[,，;；。.!！?？\n]", prefix)[-1].strip()
    if positive_intent_text(clause) != clause:
        return None
    match = re.fullmatch(
        r"(?:(?:请|现在|本次|只|仅)\s*)*"
        r"(?:计算|分析|评估|预测|使用|用|比较|对比|(?:把|将)(?:分析)?对象改为|改为)\s*"
        r"(?P<label>[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff _-]{0,79})"
        r"\s*", clause, re.I,
    )
    if match is None:
        return None
    label = match["label"].strip()
    if re.search(r"和|与|及|或|并|不是|而非|排除|\b(?:and|or|not)\b", label, re.I):
        return None
    return label


_PRIOR_TURN = r'(?:刚才|上轮|上一轮|之前|前面)'
_DESCRIPTOR_QUESTION = re.compile(
    rf'(?:请问\s*|请\s*)?(?P<prior>(?:使用|根据|基于|查看)?\s*{_PRIOR_TURN}的?'
    r'(?:(?:计算)?(?:结果|记录)[，,：:]\s*)?)?'
    rf'(?P<subject>[\w-]{{1,80}}?)?\s*(?P<subject_prior>{_PRIOR_TURN}(?=的))?(?:的)?\s*'
    r'(?:(?P<metric>分子量|MW|log\s*P)\s*(?:分别)?(?:是多少|为多少|多少|呢)|有多重)'
    r'(?:来着)?[？?。]?\s*(?P<read_only>(?:请)?(?:不要|不用|无需)重新计算[。.!！]?)?', re.I)
_DEICTIC = ('它', '那', '这个', '那个', '该分子', '这个分子', '那个分子')
_NAMED_COMPARISON_MEMBER = re.compile(
    r'(?:^\s*(?:请)?(?:比较|对比)|(?<=）)\s*(?:和|与|、))\s*'
    r'(?P<label>[\w-]{1,80})\s*（\s*(?:SMILES\s*[:：=]\s*)?(?P<smiles>[!-~]+?)\s*）', re.I)


def descriptor_context(history, session_id):
    """Return the current molecule and its ordered batch from the last turn."""
    from .property_rows import table_identity
    previous = history[-1] if history else {}
    context = previous.get('descriptor_carry', previous)
    records = {}
    for field in ('property_evidence', 'batch_property_evidence'):
        record = context.get(field)
        if (session_id and isinstance(record, dict) and record.get('session_id') == session_id
                and record.get('trace_id') and table_identity(record)):
            records[field] = record
    if records:
        records['descriptor_metric'] = context.get('descriptor_metric')
        if 'batch_property_evidence' in records and (
                context.get('agent_used') is True or context.get('batch_property_evidence_reused') is True):
            records['batch_property_evidence_reused'] = True
    return records


def descriptor_origin(row, detail=None):
    """Describe only recorded cells and the structure used to calculate them."""
    if not row or not all(finite_number(row.get(key)) for key in ('molecular_weight', 'logp')):
        return {'content': '无法核对上一轮的性质计算记录，请重新计算后查看来源。', 'status': 'partial'}
    mass, logp = row['molecular_weight'], row['logp']
    smiles = row.get('canonical_smiles') or row.get('smiles')
    if not detail and not (isinstance(smiles, str) and '.' in smiles):
        return {'content': (f'分子量 {mass:.2f} Da 和 logP {logp:.3f} 均由 RDKit 根据输入结构计算。'
                            'logP 是结构估算值，不是实验测得的分配系数。'), 'status': 'completed'}
    from rdkit import Chem
    molecule = Chem.MolFromSmiles(smiles) if isinstance(smiles, str) and smiles else None
    fragments = Chem.GetMolFrags(molecule, asMols=True) if molecule is not None else ()
    parts = [Chem.MolToSmiles(fragment) for fragment in fragments]
    chloride = any(fragment.GetNumAtoms() == 1
                   and fragment.GetAtomWithIdx(0).GetAtomicNum() == 17
                   and fragment.GetAtomWithIdx(0).GetFormalCharge() == -1 for fragment in fragments)
    if len(parts) < 2 or detail == 'chloride' and not chloride:
        return {'content': '无法从本次记录核对所问的独立离子或盐型。', 'status': 'partial'}
    components = '、'.join(f"`{part}`" for part in parts)
    included = '包含输入结构中的氯离子' if chloride else '包含所有输入片段'
    return {'content': (f'RDKit 按完整输入结构（{components}）计算。分子量 {mass:.2f} Da {included}。'
                        f'logP {logp:.3f} 是完整结构的计算值，不能直接作为游离碱的实验分配系数。'),
            'status': 'completed'}


def referenced_descriptor_row(query, context):
    """Resolve a single ordinal in the original displayed order."""
    batch = context.get('batch_property_evidence')
    if not batch:
        return None
    numbers = descriptor_positions(query, len(batch['rows']))
    if len(numbers) == 1:
        i = numbers[0]
        if 1 <= i <= len(batch['rows']):
            return batch['rows'][i - 1]
    return None


def difference_metric(query, *, unspecified=None):
    query = positive_intent_text(query)
    delta = re.search(r'(?:轻|重|相差|差了?)多少|差值|差异是多少|\b(?:difference|how much (?:lighter|heavier))\b', query, re.I)
    if not delta:
        return None
    if re.search(r'轻|重|lighter|heavier', delta[0], re.I):
        return 'molecular_weight'
    metric = r'log\s*p|分子量|摩尔质量|\b(?:(?:molecular\s+)?(?:mass|weight)|MW|Da)\b'
    complement = re.match(r'\s+(?:in|of)\s+(?:(?:the|their)\s+)?(' + metric + r')', query[delta.end():], re.I)
    if complement:
        return 'logp' if complement[1].lower().startswith('log') else 'molecular_weight'
    metrics = list(re.finditer(metric, query, re.I))
    if metrics:
        nearest = min(metrics, key=lambda m: max(m.start() - delta.end(), delta.start() - m.end(), 0))
        return 'logp' if nearest[0].lower().startswith('log') else 'molecular_weight'
    return unspecified


def subtraction_rows(query, count, positions, roles=None):
    """Bind a signed change independently of table order. None denotes an absolute gap."""
    from src.agent.contracts.displayed_row import separate_row_subtraction

    text = positive_intent_text(query)
    if re.search(r'绝对(?:值|差)|\babsolute\b', text, re.I):
        return None
    _, literal = separate_row_subtraction(text, count)
    operator = re.search(r'减去?|−|(?<=\s)-(?=\s)|\b(?:minus|subtract)\b', text, re.I)
    if operator and literal is None:
        left, right = text[:operator.start()], text[operator.end():]
        if operator[0].lower() == 'subtract':
            parts = re.split(r'\bfrom\b', right, maxsplit=1, flags=re.I)
            if len(parts) == 2:
                right, left = parts
        a, b = descriptor_positions(left, count), descriptor_positions(right, count)
        if len(a) == len(b) == 1:
            literal = (a[0], b[0])
    if literal and roles and literal != roles:
        raise ValueError('conflicting_subtraction_roles')
    pair = literal or roles
    if pair is None and not operator and not re.search(r'有符号|\bsigned\b', text, re.I):
        return None
    if not pair or len(set(pair)) != 2 or set(pair) != set(positions):
        raise ValueError('unbound_subtraction_roles')
    return pair


def descriptor_difference(batch, choice, query):
    """Render only the two bound rows and the requested unit from verified measurements."""
    from decimal import Decimal

    field = choice['field']
    try:
        signed = subtraction_rows(query, len(batch['rows']), choice['rows'])
    except ValueError:
        return '请确认要从哪一项的数值中减去哪一项。', False
    first, second = (batch['rows'][index - 1] for index in signed or choice['rows'])
    if field == 'logp':
        raw = raw_descriptor_values([first, second], field)
        pair = f"{first['smiles']} 与 {second['smiles']}"
        if not raw:
            return f'{pair} 的记录只有显示值，缺少计算差值所需的原始 logP。', False
        if signed:
            return signed_descriptor_difference(signed, raw, 'logP', ''), True
        return f'{pair} 的 logP 差值为 {abs(raw[0] - raw[1]):.6g}（按原始值）。', True
    left, right = (Decimal(str(row[field])) for row in (first, second))
    molar = choice['unit'] == 'g/mol' or re.search(r'g\s*/\s*mol|每摩尔|摩尔质量', query, re.I)
    unit = ' g/mol' if molar else ' Da'
    label = '摩尔质量' if molar else '分子量'
    if signed:
        values = raw_descriptor_values([first, second], field) or (left, right)
        return signed_descriptor_difference(signed, values, label, unit), True
    return (f"{first['smiles']}（{left}{unit}）与 {second['smiles']}（{right}{unit}）"
            f"的计算{label}相差 {abs(left-right)}{unit}。"), True


def signed_descriptor_difference(positions, values, label, unit):
    from decimal import Decimal
    delta = Decimal(str(values[0])) - Decimal(str(values[1]))
    return f'{label}（第 {positions[0]} 项 − 第 {positions[1]} 项） = {delta:.6g}{unit}。'


@dataclass(frozen=True)
class DescriptorQuestion:
    subject: str | None
    metric: str
    prior: bool
    read_only: bool

    @property
    def unnamed(self):
        return self.subject is None or self.subject in _DEICTIC

    @classmethod
    def parse(cls, query):
        match = _DESCRIPTOR_QUESTION.fullmatch(query.strip())
        if match:
            metric = 'logp' if (match['metric'] or '').lower().startswith('log') else 'molecular_weight'
            return cls(match['subject'], metric, bool(match['prior'] or match['subject_prior']), bool(match['read_only']))


def recorded_descriptor(query, history, session_id, *, selected_smiles=None):
    context = descriptor_context(history, session_id)
    single = context.get('property_evidence')
    batch = context.get('batch_property_evidence')
    rows = batch['rows'] if batch else []
    query = query.strip()
    question = DescriptorQuestion.parse(query)
    if question:
        subject, key = selected_smiles or question.subject, question.metric
        if subject is None and not question.prior:
            return None
    elif rows and context.get('descriptor_metric'):
        subject = query.rstrip('。！？!?')
        key = context['descriptor_metric']
    else:
        return None

    unnamed = question and question.unnamed and selected_smiles is None
    if selected_smiles:
        current = single and selected_smiles == single.get('canonical_smiles')
        selected = [row for row in rows if row['smiles'] == selected_smiles]
    else:
        if subject and rows:
            active = next((i for i, row in enumerate(rows, 1)
                           if single and row['smiles'] == single.get('canonical_smiles')), None)
            position = displayed_row_position(subject, active, count=len(rows))
            if position is not None:
                subject = str(position)
        current = single and (unnamed or subject and subject in (
            single.get('canonical_smiles'), single.get('molecule_label')))
        selected = [r for i, r in enumerate(rows, 1) if subject and subject in (
            r['smiles'], r.get('molecule_label'), str(i))]
    if len(selected) > 1 or (rows and unnamed and not single):
        choices = []
        for i, row in enumerate(rows, 1):
            label = row.get('molecule_label')
            name = f"{label}（{row['smiles']}）" if label else row['smiles']
            choices.append(f'{i}. {name}')
        metric = 'LogP' if key == 'logp' else '分子量'
        return {'status': 'not_calculated', 'content': f'有多个分子，你想查看哪个的{metric}？'
                + '；'.join(choices) + '。可回复序号、名称或 SMILES。',
                'history_update': {**context, 'descriptor_metric': key}}
    if rows and not selected and not selected_smiles and re.fullmatch(r'第[一二三四五六七八九十\d]+个|\d+', subject or ''):
        return {'status': 'not_calculated', 'content': f'这批共有 {len(rows)} 个分子，请按表格序号选择。',
                'history_update': {**context, 'descriptor_metric': key}}
    if selected:
        row = selected[0]
        from .property_rows import selected_property_evidence
        position = next(i for i, fact in enumerate(rows, 1) if fact is row)
        single = selected_property_evidence(batch, position)
    elif not current:
        single = None
    if not single and (selected_smiles or not question or not (question.prior or unnamed)):
        return None
    if (not single or not single.get('canonical_smiles') or type(single.get(key)) not in (int, float)
            or not math.isfinite(single[key])):
        if not context and deictic_property_match(query):
            return None
        return {'content': '没有可与该分子对应的性质记录，请核对分子名称或 SMILES。', 'status': 'not_calculated'}
    value = (f"logP 为 {single[key]:.3f}" if key == 'logp' else f"分子量为 {single[key]:.2f} Da")
    return {'content': f"结构 `{single['canonical_smiles']}` 的计算{value}。", 'status': 'completed',
            'history_update': {**context, 'property_evidence': single, 'descriptor_metric': key}}


def is_bare_structure_correction(query, smiles):
    """A replacement structure, optionally followed by a request to continue."""
    correction = (r"\s*(?:更正为|纠正为|correct(?:ed)?\s+to)\s*"
                  + re.escape(smiles)
                  + r"\s*(?:[,，]\s*)?(?:(?:请)?继续(?:(?:原来|之前|原先)的计算)?|(?:please\s+)?continue)?[。.]?\s*")
    return re.fullmatch(correction, query, re.I) is not None


def corrected_property_query(query, history):
    """Resume a narrowly specified, immediately rejected property request."""
    batch = re.fullmatch(r'\s*第(?P<ordinal>一|二|1|2)个(?:改成|改为|更正为|写错了[，,]\s*(?:应该是|应为))\s*'
                         r'(?P<smiles>[^\s，,。；;]+)\s*[，,]\s*(?:再算一次|(?:请)?继续比较)[。.!！]?\s*', query)
    if batch and history and history[-1].get('agent_used') is False:
        field = r'(?:分子量|分子式|log\s*p|tpsa|qed|hba|hbd|mw)'
        previous = re.fullmatch(
            r'\s*(?:请\s*)?(?:比较|对比)\s*(?P<first>[^\s，,。；;]+)\s*(?:和|与)\s*'
            r'(?P<second>[^\s，,。；;]+)\s*的\s*' + field
            + r'(?:\s*(?:和|与|及|、|[,，])\s*' + field + r')*\s*[。.!！]?\s*',
            history[-1].get('user', ''), re.I)
        if previous:
            from src.agent.tools.base_tool import BaseMolecularTool
            from src.agent.tools.molecular_input import parse_molecular_smiles
            parser = BaseMolecularTool('property-correction', '')
            selected = 0 if batch['ordinal'] in ('一', '1') else 1
            originals = [previous['first'], previous['second']]
            valid = []
            for value in originals + [batch['smiles']]:
                try:
                    valid.append(parse_molecular_smiles('SMILES: ' + value, parser) == [value])
                except ValueError:
                    valid.append(False)
            if not valid[selected] and valid[1 - selected] and valid[2]:
                start, end = previous.span('first' if selected == 0 else 'second')
                original_query = history[-1]['user']
                return original_query[:start] + batch['smiles'] + original_query[end:]
    if not history or not re.match(r"\s*(?:更正为|纠正为|correct(?:ed)?\s+to\b)", query, re.I):
        return query
    current = InputValidator().analyze_molecular_input(query)
    if len(current.valid_smiles) != 1 or current.blocks_execution:
        return query
    # Explicit new instructions always win. Only an otherwise bare correction
    # (optionally "please continue") may inherit the rejected operation.
    if not is_bare_structure_correction(query, current.valid_smiles[0]):
        return query
    previous = history[-1]
    old_query = previous.get("user", "")
    old = InputValidator().analyze_molecular_input(old_query)
    if previous.get("agent_used") is not False:
        return query
    if len(old.potential_smiles) == 1 and old.blocks_execution:
        old_smiles = old.potential_smiles[0]
    else:
        match = re.match(r"\s*(?:请\s*)?(?:只|仅)?(?:计算|分析|评估|查看)\s+"
                         r"(?P<smiles>[^\s，,。；;]+)\s*的\s*", old_query, re.I)
        if not match or not _pure_property_operation(old_query, match['smiles']):
            return query
        from src.agent.tools.base_tool import BaseMolecularTool
        from src.agent.tools.molecular_input import parse_molecular_smiles
        from src.system.molecular_input_parser import MolecularInputInvalid
        old_smiles = match['smiles']
        try:
            parse_molecular_smiles('SMILES: ' + old_smiles, BaseMolecularTool('property-correction', ''))
        except MolecularInputInvalid:
            pass
        else:
            return query
    if not _pure_property_operation(old_query, old_smiles):
        return query
    return old_query.replace(old_smiles, current.valid_smiles[0])


def deictic_property_match(query):
    fields = (r'(?:分子量|分子式|log\s*p|tpsa|qed|hba|hbd|可旋转键数)'
              r'(?:\s*(?:和|与|及|、|[,，])\s*'
              r'(?:分子量|分子式|log\s*p|tpsa|qed|hba|hbd|可旋转键数))*')
    return re.fullmatch(r'\s*(?:请)?(?:计算|查看)?\s*(?:刚才|上一轮)?(?:的)?(?:这个|该)分子的\s*('
                        + fields + r')\s*(?:是多少|分别是多少)?[？?。.!！]?\s*', query, re.I)


def contextual_property_query(query, history, session_id):
    """Resolve a single deictic descriptor request against the last accepted result."""
    match = deictic_property_match(query)
    lipinski = re.fullmatch(
        r'\s*(?:(?:根据|基于)(?:刚才|上一轮)的结果[，,]\s*)?'
        r'(?:请\s*判断\s*)?(?:这个分子|该分子|它)\s*(?:是否)?(?:符合|满足)\s*'
        r'Lipinski\s*(?:五规则|规则)(?:吗)?[？?。.!！]?'
        r'(?:\s*如果还缺少指标[，,]\s*请先计算再判断[。.!！?？]?)?\s*',
        query, re.I,
    )
    if not (match or lipinski) or not history:
        return query
    previous = history[-1]
    evidence = previous.get('property_evidence')
    if (previous.get('agent_used') is not True or not isinstance(evidence, dict)
            or evidence.get('session_id') != session_id
            or not evidence.get('trace_id') or not evidence.get('evidence_id')):
        return query
    from rdkit import Chem
    smiles = evidence.get('canonical_smiles')
    molecule = Chem.MolFromSmiles(smiles) if isinstance(smiles, str) else None
    if molecule is None or Chem.MolToSmiles(molecule) != smiles:
        return query
    if lipinski:
        return f'评估 SMILES: {smiles} 的 Lipinski 规则。'
    return f'计算 {smiles} 的 {match.group(1)}。'


def accepted_property_evidence(result, query, session_id):
    """Project detached, accepted runtime observations, not assistant text."""
    if not isinstance(result, Mapping):
        return None
    sequence = result.get("tool_result_sequence", [])
    if not isinstance(sequence, list):
        return None
    observations = [item for item in sequence if type(item) is dict
                    and item.get("tool_name") == "property_calculator"]
    if not observations:
        observations = [item for item in sequence if type(item) is dict
                        and item.get("tool_name") == "drug_likeness_assessment"]
    if len(observations) != 1:
        return None
    item = observations[0]
    provenance, quality = item.get("provenance"), item.get("quality")
    if (item.get("status") != "succeeded" or item.get("success") is not True
            or item.get("error") is not None
            or type(provenance) is not dict or type(quality) is not dict
            or quality.get("validated") is not True
            or not quality.get("evidence_id")
            or provenance.get("tool_name") != item["tool_name"]
            or provenance.get("demo_mode") is not False
            or provenance.get("fallback_used") is not False
            or quality.get("demo_mode") or quality.get("fallback_used")
            or not provenance.get("input_digest") or not result.get("trace_id")):
        return None
    data = item.get("data")
    if not isinstance(data, list) or len(data) != 1 or type(data[0]) is not dict:
        return None
    row = data[0]
    properties = (row.get("properties") if item["tool_name"] == "property_calculator"
                  else row.get("assessment", {}).get("molecular_properties"))
    if type(properties) is not dict:
        return None
    if item['tool_name'] == 'property_calculator':
        values = recorded_descriptor_cells(row)
    else:
        values = {key: properties[key] for key in ('molecular_weight', 'logp') if finite_number(properties.get(key))}
    if not {'molecular_weight', 'logp'} <= values.keys():
        return None
    from src.system.molecular_input_parser import parse_molecular_inputs
    from src.agent.tools.base_tool import BaseMolecularTool
    try:
        identity = parse_molecular_inputs(query, BaseMolecularTool('property_evidence', ''))
    except ValueError:
        return None
    if len(identity) != 1:
        return None
    from rdkit import Chem
    molecule = Chem.MolFromSmiles(row.get("smiles", ""))
    if molecule is None or Chem.MolToSmiles(molecule) != identity[0].canonical_smiles:
        return None
    saved = {
        **values, "smiles": row["smiles"], "canonical_smiles": Chem.MolToSmiles(molecule),
        "molecule_label": _adjacent_molecule_label(query, identity[0].smiles),
        "session_id": session_id, "trace_id": result["trace_id"],
        "evidence_id": quality["evidence_id"], "tool_version": provenance.get("tool_version"),
    }
    if item['tool_name'] == 'property_calculator' and saved['tool_version']:
        from src.agent.evidence import EvidenceLedger
        from .goal_tools import molecular_facts
        from .property_rows import row_sources
        digest = EvidenceLedger.output_digest(data)
        if (provenance.get('output_digest') in (None, digest) and all(finite_number(properties.get(k))
                for k in ('tpsa', 'qed', 'hba', 'hbd', 'rotatable_bonds'))):
            facts, _ = molecular_facts('property_calculator', data)
            saved.update(descriptor_row=facts[0], row_sources=row_sources(facts, owner=session_id,
                trace=result['trace_id'], evidence_id=quality['evidence_id'],
                provenance=dict(provenance, output_digest=digest)))
    return saved


def accepted_batch_property_evidence(result, query, session_id):
    """Keep a complete, identity-matched batch of validated descriptors."""
    from src.agent.candidate_evidence_followup import _accepted
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import expand_labeled_comparison, parse_molecular_inputs
    from rdkit import Chem

    if not session_id or not isinstance(result, Mapping) or not result.get('trace_id'):
        return None
    sequence = result.get('tool_result_sequence')
    if not isinstance(sequence, list) or len(sequence) != 1 or not _accepted(sequence[0], 'property_calculator'):
        return None
    try:
        identities = parse_molecular_inputs(expand_labeled_comparison(query), BaseMolecularTool('property_evidence', ''))
    except ValueError:
        return None
    data = sequence[0].get('data')
    expected = [item.canonical_smiles for item in identities]
    if len(expected) < 2 or len(set(expected)) != len(expected) or not isinstance(data, list) or len(data) != len(expected):
        return None
    rows = {}
    for row in data:
        if not isinstance(row, dict) or not isinstance(row.get('smiles'), str):
            return None
        molecule = Chem.MolFromSmiles(row['smiles'])
        canonical = Chem.MolToSmiles(molecule) if molecule is not None else None
        properties = row.get('properties')
        if canonical not in expected or canonical in rows or not isinstance(properties, dict):
            return None
        values = recorded_descriptor_cells(row)
        if not {'molecular_weight', 'logp', 'hba', 'hbd'} <= values.keys():
            return None
        rows[canonical] = values
    labels = {m['smiles']: m['label'] for m in _NAMED_COMPARISON_MEMBER.finditer(query)}
    for identity in identities:
        if identity.smiles in labels:
            rows[identity.canonical_smiles]['molecule_label'] = labels[identity.smiles]
    batch = {'session_id': session_id, 'trace_id': result['trace_id'],
             'evidence_id': sequence[0]['quality']['evidence_id'],
             'rows': [{'smiles': smiles, **values} for smiles, values in rows.items()]}
    provenance = sequence[0]['provenance']
    version = provenance.get('tool_version')
    from src.agent.evidence import EvidenceLedger
    if (isinstance(version, str) and version and provenance.get('demo_mode') is False
            and provenance.get('fallback_used') is False
            and provenance.get('output_digest') in (None, EvidenceLedger.output_digest(data))
            and all(all(finite_number(row['properties'].get(key)) for key in ('qed', 'tpsa', 'rotatable_bonds'))
                    for row in data)):
        from .goal_tools import molecular_facts
        facts, _ = molecular_facts('property_calculator', data)
        batch['tool_version'] = version
        for fact, saved in zip(facts, batch['rows']):
            saved.update(fact, smiles=saved['smiles'])
        from .property_rows import row_sources
        if provenance.get('input_digest'):
            batch['row_sources'] = row_sources(batch['rows'], owner=session_id, trace=result['trace_id'],
                evidence_id=batch['evidence_id'], provenance=dict(provenance, output_digest=EvidenceLedger.output_digest(data)))
    return batch


def batch_property_followup(query, history, session_id, *, references=None) -> tuple[dict, dict] | None:
    """Return the visible answer and the evidence to save in this turn's history."""
    reply = batch_lipinski_followup(query, history, session_id, references=references)
    history_update = {}
    if reply is None:
        reply = batch_logp_followup(query, history, session_id)
        if reply and 'reused_evidence' in reply:
            history_update = descriptor_context(history, session_id)
    if reply is None:
        return None

    return record_property_reply(reply, history_update)


def record_property_reply(reply, history_update):
    if 'pending' in reply:
        history_update['batch_lipinski_pending'] = deepcopy(reply['pending'])
    if 'reused_evidence' in reply:
        history_update['batch_property_evidence'] = deepcopy(reply['reused_evidence'])
        history_update['batch_property_evidence_reused'] = True
    return {'content': reply['content'], 'status': reply['status']}, history_update


_FIRST_PAIR = frozenset(('前两个', '前两种', '前两行'))
_SMILES_TOKEN = re.compile(r'[A-Za-z0-9@+\-\[\]()\\/=#$%.*:]+')


def _short_pair_reply(query):
    """Compatibility with bare replies when no Pi selection is available."""
    text = query.strip().rstrip('。.!！?？').strip().removeprefix('请').removeprefix('选择').strip()
    if text in _FIRST_PAIR:
        return [text]
    refs = [re.sub(r'^SMILES\s*[:：=]\s*', '', part.strip(), flags=re.I)
            for part in re.split('[和与、]', text)]
    if len(refs) == 2 and all(_SMILES_TOKEN.fullmatch(ref) or displayed_row_position(ref, count=1) is not None
                              for ref in refs):
        return refs
    return None


def _lipinski_row_positions(query, references, rows):
    """Bind quoted operands in order without treating SMILES fragments as rows."""
    from .displayed_science import descriptor_matches
    if not references or not all(isinstance(ref, str) and ref for ref in references):
        return []
    text = positive_intent_text(query).rstrip().rstrip('。.!！?？')
    if len(references) == 1 and references[0] in _FIRST_PAIR and references[0] in text:
        return [1, 2]
    order = [row['smiles'] for row in rows]
    structures = None
    positions = []
    offset = 0
    for ref in references:
        start = text.find(ref, offset)
        if start < 0:
            return []
        offset = start + len(ref)
        if ref.isdecimal() and ((start and text[start - 1].isdigit()) or text[offset:offset + 1].isdigit()):
            return []
        try:
            indices = descriptor_positions(ref, len(rows))
        except ValueError:
            return []
        index = displayed_row_position(ref, count=len(rows))
        if indices or index is not None:
            positions.extend(indices or [index])
            continue
        if structures is None:
            from .default_tool_selection import selection_subjects
            structures = {value for key, value in selection_subjects(text, for_read=True).items()
                          if key.startswith('smiles:')}
        matches = descriptor_matches(ref, order) if ref in structures else []
        if len(matches) != 1:
            return []
        positions.extend(matches)
    return positions


def batch_lipinski_followup(query, history, session_id, *, references=None):
    """Evaluate the four Ro5 thresholds using the immediately prior batch."""
    from .property_rows import table_identity
    previous = history[-1] if history else {}
    pending = previous.get('batch_lipinski_pending')
    if isinstance(pending, dict) and references is None:
        references = _short_pair_reply(query)
    if references is not None and isinstance(pending, dict):
        if (not session_id or pending.get('session_id') != session_id or not pending.get('trace_id')
                or not table_identity(pending) or not pending.get('rows')):
            return {'content': '无法核对待选择的分子记录，请重新提交。', 'status': 'not_calculated'}
        rows = pending['rows']
        indices = _lipinski_row_positions(query, references, rows)
        if len(set(indices)) != 2 or len(indices) != 2 or not all(i and 1 <= i <= len(rows) for i in indices):
            return {'content': f'请从上一轮的 {len(rows)} 个结构中指定两个不同的结构或序号。',
                    'status': 'not_calculated', 'pending': pending}
        return recorded_lipinski_check(pending, indices, pair=True)
    match = re.fullmatch(
        r'\s*(?:(?:根据|基于)(?:刚才|上一轮)的结果[，,]\s*)?(?:请)?分别判断'
        r'(?P<subject>这两个|这两种|这些)分子是否符合\s*Lipinski\s*(?:五规则|规则)[。.!！?？]?\s*',
        query, re.I)
    if not match:
        return None
    context = descriptor_context(history, session_id)
    evidence = context.get('batch_property_evidence')
    if not context.get('batch_property_evidence_reused') or not evidence.get('rows'):
        return {'content': '无法核对上一轮完整的分子性质记录，请先比较这些分子的性质。', 'status': 'not_calculated'}
    return recorded_lipinski_check(evidence, [], pair=match.group('subject') != '这些')


def recorded_lipinski_check(evidence, indices, *, pair):
    if indices:
        rows = evidence['rows']
        evidence = {**evidence, 'rows': [rows[i - 1] for i in indices]}
        if evidence.get('row_sources'):
            evidence['row_sources'] = [evidence['row_sources'][i - 1] for i in indices]
    if pair and len(evidence['rows']) != 2:
        return {'content': f"上一轮包含 {len(evidence['rows'])} 个分子，请按表格顺序选择（例如“前两个”），或给出两个 SMILES。",
                'status': 'not_calculated', 'pending': evidence}
    lines = ['| SMILES | MW (Da) | logP | HBA | HBD | 阈值检查 |', '|---|---:|---:|---:|---:|---|']
    uncertain = False
    for row in evidence['rows']:
        checks = lipinski_checks(row, rounded=True, raw_properties=row.get('raw_properties'))
        ambiguous = any(c['satisfied'] is None for c in checks)
        violations = sum(c['satisfied'] is False for c in checks)
        verdict = '舍入导致边界未确定' if ambiguous else (f'超过 {violations} 项阈值' if violations else '四项均未超过阈值')
        uncertain |= ambiguous
        lines.append(f"| `{row['smiles']}` | {row['molecular_weight']:.2f} | {row['logp']:.3f} | {row['hba']} | {row['hbd']} | {verdict} |")
    labels = {'molecular_weight': 'MW', 'logp': 'logP', 'hba': 'HBA', 'hbd': 'HBD'}
    limits = '、'.join(f'{labels[key]} ≤ {value}' for key, value in LIPINSKI_LIMITS.items())
    lines.append(f'阈值为 {limits}；规则筛选不能证明口服生物利用度或疗效。')
    return {'content': '\n'.join(lines), 'status': 'partial' if uncertain else 'completed',
            'reused_evidence': evidence}


def raw_descriptor_values(rows, key):
    values = [(row.get('raw_properties') or {}).get(key) for row in rows]
    if all(type(value) in (int, float) and math.isfinite(value) for value in values):
        return values
    return None


def bind_display_extrema(requests, query):
    from src.agent.contracts.comparison_presentation import without_comparison_presentation
    from src.agent.planning.request_parsing import request_clauses
    if type(requests) is not list or len(requests) > 4:
        raise ValueError
    punctuation = ' \t\n\r，,。.!！?？；;'
    clauses = {c.strip(punctuation) for c in request_clauses(positive_intent_text(query))}
    seen = set()
    for request in requests:
        if type(request) is not dict or set(request) != {'field', 'order', 'request_ref'}:
            raise ValueError
        field, order, ref = request['field'], request['order'], request['request_ref']
        if (field not in ('molecular_weight', 'logp') or order not in ('min', 'max') or (field, order) in seen
                or type(ref) is not str or ref.strip(punctuation) not in clauses
                or not without_comparison_presentation(ref.strip(punctuation)).strip()):
            raise ValueError
        seen.add((field, order))
    return requests


def descriptor_extrema(rows, requests):
    """Compare at verified precision; a shared rounded display alone cannot establish a tie."""
    labels = {'molecular_weight': ('分子量', '小', '大'), 'logp': (' logP ', '低', '高')}
    lines = []
    complete = True
    for request in requests:
        field, order = request['field'], request['order']
        label, low, high = labels[field]
        raw = raw_descriptor_values(rows, field)
        shown = [r['properties'].get(field) for r in rows]
        if not all(finite_number(value) for value in shown):
            lines.append(f'{label.strip()} 的记录不全，无法确定极值。')
            complete = False
            continue
        values = raw or shown
        extreme = (max if order == 'max' else min)(values)
        winners = [r['smiles'] for r, value in zip(rows, values) if value == extreme]
        if len(winners) > 1 and raw is None:
            lines.append('、'.join(winners) + f' 的{label.strip()}显示值相同，现有精度无法确认高低。')
            complete = False
            continue
        conclusion = '、'.join(winners) + ('并列' if len(winners) > 1 else '') + '计算' + label
        conclusion += '最' + (high if order == 'max' else low)
        if raw and len(set(shown)) < len(set(raw)):
            conclusion += f'（按原始值 {extreme:.12g}）'
        lines.append(conclusion + '。')
    return lines, complete


def batch_logp_followup(query, history, session_id):
    """Compare stored logP values in the original display order."""
    match = re.fullmatch(
        r'\s*(?P<prior>(?:(?:刚才|之前|上一轮)(?:比较的)?)?'
        r'(?:(?:这|那)?(?P<pair>两个|两种)|这批|那批|整批)(?:分子)?[，,]?\s*)?'
        r'哪(?:一)?个(?:分子)?的?\s*log\s*p\s*(?:更|较|最)(?P<direction>高|低)'
        r'(?:[？?，,]\s*(?P<delta>差(?:值)?(?:是)?多少))?[？?。.!！]?'
        r'(?:\s*仅根据(?:刚才|之前|上一轮)的计算回答[。.!！]?)?\s*', query, re.I)
    if not match:
        return None
    context = descriptor_context(history, session_id)
    evidence = context.get('batch_property_evidence')
    if not evidence and not match['prior']:
        return None  # Other workflows may own an implicit candidate comparison.
    rows = evidence.get('rows', []) if evidence else []
    if (not context.get('batch_property_evidence_reused') or not isinstance(rows, list) or len(rows) < 2
            or (match['pair'] and len(rows) != 2)):
        return {'content': '无法核对要比较的分子性质记录，请提供要比较的 SMILES。',
                'status': 'not_calculated'}
    values = [row.get('logp') for row in rows]
    if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
        return {'content': '上一轮缺少可比较的 LogP 数据，请重新计算。', 'status': 'not_calculated'}
    listings = '；'.join(f"`{row['smiles']}`：{row['logp']:.3f}" for row in rows)
    raw = raw_descriptor_values(rows, 'logp')
    if not raw and match['delta']:
        return {'content': f'{listings}。缺少计算差值所需的原始 logP。', 'status': 'partial',
                'reused_evidence': evidence}
    ordering = raw or values
    difference = max(ordering) - min(ordering)
    delta = f'{difference:.6g}（按原始值）' if raw else f'{difference:.3f}（按显示值）'
    status = 'completed'
    direction = match['direction']
    extreme = max(ordering) if direction == '高' else min(ordering)
    contenders = [row['smiles'] for row, value in zip(rows, ordering)
                  if value == extreme or (not raw and abs(value - extreme) < 0.001)]
    if len(contenders) > 1:
        conclusion = '、'.join(contenders) + (' 的计算值并列。' if raw else ' 的显示值相近，无法根据当前精度确定高低。')
        if not raw:
            status = 'partial'
    elif len(rows) == 2:
        conclusion = f"`{contenders[0]}` 的 LogP 更{direction}，差值为 {delta}。"
    else:
        conclusion = f"`{contenders[0]}` 的 LogP 最{direction}，最高与最低的差值为 {delta}。"
    return {'content': f"{listings}。\n\n{conclusion}",
            'status': status, 'reused_evidence': evidence}


def descriptor_answer(query, current, history, session_id):
    """Render only the explicitly limited MW/logP request, with source IDs."""
    result = descriptor_result(query, current, history, session_id)
    return result["final_answer"] if result is not None else None


def batch_descriptor_comparison(rows, metrics):
    """Compare verified descriptor rows and retain ties at the available precision."""
    from decimal import Decimal
    if len(rows) < 2:
        return ''
    fields = {'mw': ('分子量', 'molecular_weight'), 'logp': ('logP', 'logp'),
              'hba': ('HBA', 'hba'), 'hbd': ('HBD', 'hbd'),
              'tpsa': ('TPSA', 'tpsa'), 'qed': ('QED', 'qed'),
              'rotatable_bonds': ('可旋转键数', 'rotatable_bonds')}
    comparisons = []
    for metric in metrics:
        if metric not in fields:
            continue
        label, key = fields[metric]
        shown = [row['properties'].get(key) for row in rows]
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in shown):
            continue
        raw = raw_descriptor_values(rows, key)
        values = raw or shown
        rounded = raw is None and metric in {'mw', 'logp', 'tpsa', 'qed'}
        names = [row.get('smiles') or f'第{i}项' for i, row in enumerate(rows, 1)]
        if len(rows) > 2:
            groups = ['、'.join(names[i] for i, v in enumerate(values) if v == value)
                      for value in sorted(set(values), reverse=True)]
            relation = '从高到低为 ' + ' > '.join(groups)
            if len(groups) < len(rows):
                relation += '（同组显示值相同，舍入精度不足以判断差异）' if rounded else '（同组并列）'
        elif values[0] == values[1]:
            relation = '显示值相同，舍入精度不足以判断差异' if rounded else '两者相同'
        else:
            high = 0 if values[0] > values[1] else 1
            relation = ('第一个' if high == 0 else '第二个') + '结构较高'
            if all(row.get('smiles') for row in rows):
                direction = '重' if metric == 'mw' else '高'
                relation += f'，{names[high]} 比 {names[1-high]} {direction}'
                diff = abs(Decimal(str(shown[0])) - Decimal(str(shown[1])))
                unit = ' Da' if metric == 'mw' else ' Å²' if metric == 'tpsa' else ''
                if metric == 'logp' and raw is not None:
                    if not diff:
                        relation += '（显示值相同，按原始数值比较）'
                    relation += f'，按原始值相差 {abs(raw[0]-raw[1]):.6g}'
                else:
                    relation += f'，按显示值相差 {diff}{unit}' if diff else '（显示值相同，按原始数值比较）'
        comparisons.append(f'{label}：{relation}')
    return '；'.join(comparisons) + '。' if comparisons else ''


def descriptor_result(query, current, history, session_id):
    """Project answer coverage separately from successful tool execution."""
    positive = positive_intent_text(query)
    prior_comparison = re.search(
        r'[，,]\s*(?:并|以及)?\s*与(?:刚才|之前|上一轮)(?:的)?(?:分子|结果)(?:比较|对比)\s*[。.!！?？]?\s*$',
        positive,
    )
    if (not (restricted_properties(query) or prior_comparison)
            or not re.search(r"分子量|molecular\s+weight|\bmw\b", positive, re.I)
            or not re.search(r"logp", positive, re.I)):
        return None
    compare = bool(re.search(r"比较|对比|\bcompare\b", positive, re.I))
    previous = history[-1].get("property_evidence") if history else None
    issues = []
    if compare:
        reference = re.search(r"刚才|之前|上一个|上一轮|previous|earlier", positive, re.I)
        named = re.search(r"(?:刚才|之前|上一轮)(?:的)?([^，,。\s]+?)的(?:分子量|性质)", positive)
        if (not reference or not isinstance(previous, dict)
                or previous.get("session_id") != session_id
                or (named and named[1].casefold() != (previous.get("molecule_label") or "").casefold())):
            issues.append("无法完成比较：缺少当前聊天上一轮可唯一对应的已验证性质证据。请提供两个分子的明确 SMILES 后重试；未猜测历史数值。")
            # Keep the accepted current descriptors, without inventing a
            # historical row or presenting this as a completed comparison.
            compare = False
    if current is None:
        issues.append("无法完成比较或性质展示：当前分子的已验证分子量/logP 证据不可用。")
        return {"final_answer": "\n".join(issues), "success": False,
                "status": "partial", "partial": True, "warnings": issues}
    rows = [("上轮（复用）", previous), ("本轮", current)] if compare else [("本轮", current)]
    lines = ["分子性质比较" if compare else "分子性质", "",
             "| 对象（SMILES） | 分子量 (Da) | logP（无量纲） |",
             "|---|---:|---:|"]
    for label, evidence in rows:
        lines.append(f"| {label} `{evidence['smiles']}` | {evidence['molecular_weight']:.2f} | {evidence['logp']:.3f} |")
    # Summary presentation renders structured warnings separately above the
    # table; retain the issue in the full answer without repeating it there.
    summary_answer = '\n'.join(lines)
    lines.extend(["", "来源：RDKit 计算描述符，非实测值；logP 为结构估算，不是 ADMET 模型预测。"])
    for label, evidence in rows:
        lines.append(f"- {label}：property_calculator v{evidence['tool_version']}；"
                     f"trace `{evidence['trace_id']}`；证据 `{evidence['evidence_id']}`。")
    if compare:
        lines.append("上轮数值仅复用上述成功且通过验证的工具结果，未重新计算或继承上轮工具请求。")
    return {"final_answer": "\n".join(issues + ([""] if issues else []) + lines),
            "summary_answer": summary_answer,
            "success": not issues, "status": "partial" if issues else "completed",
            "partial": bool(issues), "warnings": issues}
