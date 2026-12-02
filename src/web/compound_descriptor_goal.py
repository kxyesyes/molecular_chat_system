"""Bind independent descriptor reads and calculations to spans of one homepage message."""
from dataclasses import dataclass
import json

from src.agent.contracts.decision import DecisionProtocolError, FinishDecision, decode_protocol_json
from src.agent.pi_runtime.provider import ModelProviderAdapter
from src.agent.planning.request_parsing import positive_intent_text, request_clauses
from src.agent.property_constraints import finite_number
from src.agent.scientific_session.web_requirements import external_operation_requested, named_analysis_tools
from .decision_request import DecisionAdmissionError
from .default_tool_selection import selection_subjects
from .goal_condition import preview_requested, threshold_request


def possible_descriptor_goal(query, history):
    """Offer interpretation when there is prior descriptor state and a new rules request."""
    previous = history[-1] if history else {}
    if not any(k in previous for k in ('property_evidence', 'batch_property_evidence', 'descriptor_carry')):
        return None
    tools = named_analysis_tools(query)
    if 'drug_likeness_assessment' not in tools or external_operation_requested(query):
        return None
    clauses = request_clauses(query)
    if 2 <= len(clauses) <= 64 and any(k.startswith('smiles:') for k in selection_subjects(positive_intent_text(query))):
        return clauses
    return None


@dataclass(frozen=True)
class CompoundDescriptorGoal:
    read_clause: str
    work_clause: str
    fields: tuple[str, ...]
    read_first: bool

    @classmethod
    def bind(cls, proposed, clauses):
        """The model selects contiguous spans; only original user text reaches the executor."""
        fields = proposed.get('fields')
        if (proposed.keys() != {'operation', 'read', 'work', 'fields'} or proposed['operation'] != 'descriptor_origin'
                or type(fields) is not list or not 1 <= len(fields) <= 2
                or any(field not in ('logp', 'molecular_weight') for field in fields) or len(set(fields)) != len(fields)):
            raise ValueError
        read, work = proposed['read'], proposed['work']
        if any(type(s) is not list or len(s) != 2 or any(type(i) is not int for i in s)
               or not 1 <= s[0] <= s[1] <= len(clauses) for s in (read, work)):
            raise ValueError
        first, last = sorted((read, work))
        if first[0] != 1 or first[1] + 1 != last[0] or last[1] != len(clauses):
            raise ValueError
        read_text = ''.join(clauses[read[0] - 1:read[1]]).strip()
        work_text = ''.join(clauses[work[0] - 1:work[1]]).strip()
        work_tools = set(named_analysis_tools(work_text))
        whole = ''.join(clauses)
        if (set(named_analysis_tools(read_text)) - {'property_calculator'}
                or 'drug_likeness_assessment' not in work_tools
                or work_tools - {'property_calculator', 'drug_likeness_assessment'}
                or not any(k.startswith('smiles:') for k in selection_subjects(positive_intent_text(work_text)))
                or threshold_request(whole) and not threshold_request(work_text)
                or preview_requested(whole) and not preview_requested(work_text)):
            raise ValueError
        return cls(read_text, work_text, tuple(fields), read == first)

    def origin(self, record):
        from rdkit import Chem
        smiles = record.get('canonical_smiles')
        named = [v for k, v in selection_subjects(self.read_clause).items() if k.startswith('smiles:')]
        if not smiles or any(Chem.CanonSmiles(value) != smiles for value in named):
            return '无法核对所问结构在上一轮的性质记录和来源。', False
        lines, complete = [], True
        for field in self.fields:
            label = 'logP' if field == 'logp' else '分子量'
            if not finite_number(record.get(field)):
                lines.append(f'旧记录缺少可核对的{label}。')
                complete = False
            elif field == 'logp':
                lines.append(f"{smiles} 的 logP 为 {record[field]:g}，来自 RDKit 对该结构的估算。")
            else:
                lines.append(f"{smiles} 的分子量为 {record[field]:g} Da，由 RDKit 根据结构计算。")
        return '\n'.join(lines), complete


async def propose_descriptor_goal(model, mode, clauses, record, *, timeout_seconds, max_tokens, input_budget):
    subject = record.get('canonical_smiles')
    source = None
    if subject:
        fields = [k for k in ('logp', 'molecular_weight') if finite_number(record.get(k))]
        source = {'smiles': subject, 'fields': fields}
    request = {'clauses': dict(enumerate(clauses, 1)), 'previous_descriptor_record': source}
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}],
        timeout_seconds, system_message={'role': 'system', 'content':
            'Determine whether the original numbered clauses ask for TWO independent operations: the origin '
            'of an earlier descriptor and new molecular property/drug-likeness work. Understand their meaning, '
            'even when the user uses different terminology. Return a version 1 finish/chat decision with empty '
            'evidence_ids. Put only JSON in text. For this combination use {"operation":"descriptor_origin",'
            '"read":[first,last],"work":[first,last],"fields":["logp"]}. Use inclusive 1-based clause ranges '
            'in either order, covering every clause exactly once. Fields are logp and molecular_weight; include '
            'only those whose origin is requested. A missing previous record will be reported independently. '
            'Keep every threshold, preview, negation, or other modifier '
            'with the action it qualifies. Return {} for a single task, unsplittable condition, ambiguous '
            'reference, or any other operation. Do not answer, provide numbers, or execute a tool.'},
        temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    decision = response.decision
    if response.success and isinstance(decision, FinishDecision) and decision.response_kind == 'chat' and not decision.evidence_ids:
        try:
            value = decode_protocol_json(decision.text, max_bytes=2048, max_depth=3)
            if value == {}:
                return None
            if isinstance(value, dict):
                return CompoundDescriptorGoal.bind(value, clauses)
        except (ValueError, DecisionProtocolError):
            pass
    raise DecisionAdmissionError('request_clarification_required')
