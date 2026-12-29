"""A non-executable obligation view for the bounded comparison workflow.

Molecular operands and complete display clauses are not metric lists. Both Web
entry points use this view; neither can fall back to activity-only execution
when an unreviewed comparison obligation remains.
"""
from dataclasses import dataclass
import re

from src.agent.contracts.comparison_presentation import (
    ACTIVITY_RANKINGS, ActivityFilter, activity_literals, without_comparison_presentation,
)
from src.agent.planning.evaluation_request import (
    REPORT_SCOPE_FIELDS, deferred_report_clauses, partition_measurement, report_covers, report_matches_review, report_parts,
    report_permitted, report_structures, valid_report_tools,
)
from src.agent.planning.request_parsing import positive_intent_text
from src.agent.tools.base_tool import BaseMolecularTool
from src.system.molecular_input_parser import parse_molecular_inputs
from src.target_identifiers import TARGET_PATTERN


# Compatibility labels from the existing named-comparison workflow, not a name
# resolver. Structures remain the only dispatched identities. Unrecognized
# labels require an explicit SMILES list; arbitrary prose is never a label.
_COMPOUND_LABELS = ('阿司匹林', '对乙酰氨基酚', '咖啡因')
COMPARISON_PROPERTY_TERMS = re.compile(
    r'(?:分子)?(?:理化)?性质|分子量|'
    r'(?<![A-Za-z0-9_])(?:molecular\s+propert(?:y|ies)|propert(?:y|ies)|'
    r'molecular\s+weight|MW|logP|TPSA|QED|HBA|HBD)(?![A-Za-z0-9_])', re.I,
)

@dataclass(frozen=True)
class ComparisonRequest:
    obligation_text: str
    supported: bool


_MEASUREMENTS = {
    'property_calculator': 'properties',
    'admet_predictor': 'admet',
    'activity_predictor': 'activity',
}


def comparison_literals(query, proposal, structures):
    """Bind display parameters only inside the agreed request."""
    _, work = report_parts(query, proposal)
    numbers = activity_literals(work, structures)
    if 'batch_size' in proposal:
        literal = proposal['batch_size']
        counts = [n for n in numbers if n[0] == literal]
        if literal != str(len(structures)) or len(counts) != 1:
            return None
        numbers.remove(counts[0])
    return numbers


@dataclass(frozen=True)
class ComparisonInputs:
    query: str
    smiles: tuple[str, ...]
    structures: tuple[str, ...]
    target: str
    available_tools: tuple[str, ...]
    speaker_text: str | None = None

    @property
    def rows(self):
        return list(range(1, len(self.smiles) + 1))

    def deferred_clauses(self):
        return deferred_report_clauses(self.query)

    def proposed_partition(self, scope):
        # Pi chooses the presentation, never the target, row IDs or their input order.
        if type(scope) is not dict or 'order' not in scope:
            raise ValueError('unverified_comparison_order')
        roles = scope.copy()
        order = roles.pop('order')
        display = {key: roles.pop(key) for key in ('filter', 'batch_size') if key in roles}
        return dict(rows=self.rows, target=self.target, order=order, **display,
                    **partition_measurement(self.query, self.available_tools, roles))

    def accepts(self, proposal, *, scoped=False):
        from src.agent.scientific_session.web_requirements import named_analysis_tools
        if type(proposal) is not dict or proposal.get('order') not in ('input', *ACTIVITY_RANKINGS):
            return False
        fields = REPORT_SCOPE_FIELDS | {'holds'} if scoped else REPORT_SCOPE_FIELDS
        tools = proposal.get('tools')
        # A single activity request may also need the independent row check.
        if (not valid_report_tools(tools, self.available_tools) or 'activity_predictor' not in tools
                or set(proposal) - fields - {'filter', 'batch_size'}
                != {'rows', 'tools', 'target', 'order'}
                or proposal['rows'] != self.rows or proposal['target'] != self.target
                or not all(type(i) is int for i in proposal['rows'])):
            return False
        if not scoped:
            topics = set(named_analysis_tools(positive_intent_text(self.query))) - {'candidate_ranker'}
            if not report_permitted(self.query, proposal) or not report_covers(
                    self.query, proposal, topics, structures=self.structures):
                return False
        numbers = comparison_literals(self.query, proposal, self.structures)
        if numbers is None:
            return False
        if 'filter' in proposal:
            if not ActivityFilter.bind(proposal['filter'], numbers):
                return False
        elif numbers:
            # An unbound operand could change the requested selection.
            return False
        # Molecular tokens may look like field IDs. Mask only complete verified
        # operands and the report's native pIC50 field, never the surrounding text.
        from src.agent.contracts.descriptor_request import UNREVIEWED_METRICS
        from src.agent.contracts.property_ranking_request import supported_columns
        fields = dict(UNREVIEWED_METRICS)['pic50'].sub(' ', self.query if scoped else positive_intent_text(self.query))
        return supported_columns(fields, structures=self.structures)

    def matches_review(self, proposal, review):
        expected = dict(order=proposal['order'], measurements=[_MEASUREMENTS[t] for t in proposal['tools']])
        expected.update({key: proposal[key] for key in ('filter', 'batch_size') if key in proposal})
        if self.speaker_text:
            expected.update(role='speaker', structures=list(self.structures))
        return report_matches_review(self.query, proposal, review, **expected)

    def bind(self, record):
        """Revalidate the original operands, both model readings and current permissions."""
        if type(record) is not dict or record.get('source') != self.query:
            return None
        proposal = {k: v for k, v in record.items() if k not in ('source', 'review')}
        review = record.get('review')
        scoped = type(review) is dict and 'permission' in review
        if not self.accepts(proposal, scoped=scoped) or not self.matches_review(proposal, review):
            return None
        from src.agent.contracts.concept_request import computation_restricted
        from src.agent.tools.activity_input import activity_target
        # A possible target is enough to ask about scope. Only the original,
        # unambiguous, supported target can be used for a prediction.
        if (computation_restricted(self.query)
                or not activity_target(self.query, BaseMolecularTool('comparison', '').validate_smiles)):
            return None
        return tuple(proposal['tools'])


def comparison_inputs(query, allowed_tools):
    """Bind the original batch under the permissions in effect now."""
    from src.agent.contracts.displayed_row import has_prediction_row
    from src.agent.evidence_followup import _canonical
    from src.agent.scientific_session.web_requirements import external_operation_requested
    from src.agent.tools.activity_input import requested_activity_endpoint, requested_activity_targets
    from src.system.redaction import contains_secret_material

    if ('activity_predictor' not in allowed_tools or not TARGET_PATTERN.search(query)
            or has_prediction_row(query) or external_operation_requested(query) or contains_secret_material(query)):
        return None
    try:
        targets = requested_activity_targets(query)
        if len(targets) != 1 or requested_activity_endpoint(query) not in (None, 'pIC50'):
            return None
        tools = tuple(t for t in _MEASUREMENTS if t in allowed_tools)
        structures, speaker_text = report_structures(query)
        smiles = tuple(dict.fromkeys(_canonical(value) for value in structures))
        # The original fields determine whether this is a batch. Equivalent
        # structures still need one review, but share a single tool row.
        if len(structures) < 2 or None in smiles:
            return None
    except ValueError:
        return None
    return ComparisonInputs(query, smiles, structures, targets[0], tools, speaker_text)


def _whole_structure(text):
    """Validate exactly one field, never extract a structure from request prose."""
    value = text.strip()
    # The shared request parser accepts multiple fields and surrounding prose.
    # Enforce its single-field precondition before using its RDKit validation.
    if not value or re.search(r'[\s；;。]', value):
        return False
    try:
        parsed = parse_molecular_inputs('SMILES: ' + value, BaseMolecularTool('comparison_input', ''))
        return len(parsed) == 1
    except ValueError:
        return False


def _whole_subject_list(text):
    # Finding structures in prose is not proof that the prose is only a list.
    # Split once and validate each complete field. Building repeated regex
    # alternatives from candidates causes exponential backtracking on duplicates.
    members = re.split(r'和|与|及|、|，|,|\band\b', text, flags=re.I)
    collective = re.search(r'([一二两三四五六七八九十]+|[0-9]+)者\s*$', members[-1])
    if collective:
        from src.agent.contracts.displayed_row import ordinal_number
        if ordinal_number(collective[1]) != len(members):
            return False
        members[-1] = members[-1][:collective.start()]
    for member in members:
        value = member.strip()
        named_structure = re.fullmatch(r'[\u4e00-\u9fff]{1,32}\s*（(.+)）', value)
        if named_structure:
            label = value[:value.index('（')].strip()
            if re.search(r'预测|计算|分析|测定|评估|检索|对接|生成|设计', label):
                return False
            value = named_structure.group(1)
            value = re.sub(r'^\s*SMILES\s*[:：=]\s*', '', value, flags=re.I)
        else:
            named_structure = re.fullmatch(r'([\u4e00-\u9fff]{1,32})\s+([^\s]+)', value)
            if named_structure:
                if re.search(r'预测|计算|分析|测定|评估|检索|对接|生成|设计', named_structure.group(1)):
                    return False
                value = named_structure.group(2)
        for label in _COMPOUND_LABELS:
            if (value.startswith(label) and len(value) > len(label)
                    and value[len(label)].isspace()):
                value = value[len(label):].lstrip()
                break
        if not _whole_structure(value):
            return False
    return True


def comparison_request(query):
    text = without_comparison_presentation(positive_intent_text(query))
    # Keep the legacy English form for direct callers. Any further ranking
    # or explicit criterion remains a separate, unsupported obligation.
    text = re.sub(r'^(\s*compare)\s+and\s+rank\b', r'\1', text, flags=re.I)
    # Chinese subject names may accompany structures. Only a grammatical
    # subject before 的 is separate from obligations; later 的 stays visible.
    subject = re.match(r'^\s*请?\s*(?:只|仅)?(?:比较|对比)([^的。；;]+)的', text)
    if subject and _whole_subject_list(subject[1]):
        text = text[subject.end():]

    # English for-objects contain an explicit list, not an arbitrary trailing
    # instruction. Validate each complete token and leave unknown words visible.
    def english_objects(match):
        body = match[1].rstrip()
        terminator = '.' if body.endswith('.') else ''
        candidate = body[:-1] if terminator else body
        tokens = re.split(r'\s+(?:and|or)\s+|\s*,\s*', candidate.strip(), flags=re.I)
        if not tokens or any(not _whole_structure(token) for token in tokens):
            return match[0]
        return ' ' + terminator

    text = re.sub(r'\bfor\s+([^;；。!?\n]+)', english_objects, text, flags=re.I)
    # A labelled field is authoritative in its entirety. Do not trim dots or
    # suffixes here, and do not let a valid first structure hide extra text.
    text = re.sub(r'(?<![A-Za-z0-9_])SMILES\s*[:：=][ \t]*([^\r\n；。;]+)',
                  lambda match: ' ' if _whole_structure(match[1]) else match[0],
                  text, flags=re.I)
    text = TARGET_PATTERN.sub(' ', text)
    # English words require ASCII token boundaries (Chinese may be adjacent);
    # Chinese capabilities are
    # removed separately so FooMetric活性 cannot hide inside a known substring.
    reviewed = (
        r'(?<![A-Za-z0-9_])(?:please|compare|and|ADMET|ADME|activity|'
        r'potency|pIC50|'
        r'predict|prediction|calculate|including|include|with)(?![A-Za-z0-9_])|'
        r'活性预测|活性|完整|针对|预测|计算|比较|对比|的|和|与|以及|及'
    )
    remaining = re.sub(reviewed, ' ', COMPARISON_PROPERTY_TERMS.sub(' ', text), flags=re.I)
    supported = not re.search(r'[^\s，,；;。.!?！？、]', remaining)
    return ComparisonRequest(text, supported)
