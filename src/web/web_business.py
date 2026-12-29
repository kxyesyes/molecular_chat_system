"""Socket-local scientific projections; no model or workflow execution.

The runtime creates one object per accepted turn. Its detached entry is published
only after terminal delivery, separately from ordinary model conversation history.
"""
from copy import deepcopy
from functools import cached_property
import html
import json
import logging
import re

from src.agent import evidence_followup
from src.agent.target_structure_followup import target_facts
from src.agent.contracts import RunOutcome
from src.agent.contracts.comparison_presentation import (
    ACTIVITY_RANKINGS, ACTIVITY_VIEW_FIELDS, ActivityFilter, activity_literals,
)
from src.agent.contracts.descriptor_request import PROFILE_TOOLS
from src.agent.property_constraints import bounded_calculation as bound_property_calculation
from . import property_comparison
from .property_constraints import generation_constraint_report
from .result_readback import PAPER_ORDINAL, displayed_papers, pmid_offer, verified_abstract


logger = logging.getLogger(__name__)
UNVERIFIED_NAME_WARNING = '名称与所给结构的对应关系未核验；结果基于提供的 SMILES。'
_DOCKING_PREPARATION_ADVICE = ('本次尚未核验受体、配体结构或口袋。'
    '对接前需确认受体链、构象、缺失残基及配体和辅因子；准备受体的质子化状态、氢和必要的水。'
    '还需生成并检查配体三维构象和质子化状态，并依据经核实的口袋或参考配体确定对接盒子的中心与大小（Å）。'
    '随后应检查工具可用性和参数，并考虑用已知共晶配体重对接验证流程。'
    '本次未检索或准备结构，也未执行对接；对接评分不能直接等同于实验亲和力。')


def research_abstract_message(source, question):
    identifiers = re.findall(r'(?<![A-Za-z0-9])[A-Za-z]{1,4}[0-9]{1,5}[A-Za-z]{1,3}(?![A-Za-z0-9])', question)
    missing = list(dict.fromkeys(identifier for identifier in identifiers
        if not re.search(r'(?<![A-Za-z0-9])' + re.escape(identifier) + r'(?![A-Za-z0-9])',
                         source['abstract'], re.I)))
    note = (f"摘要中未出现 {'、'.join(missing)}；不能据此判断全文是否有相关实验。" if missing else '')
    return (f"已找到 [PubMed {source['pmid']}]({source['url']}) 的摘要。" + note
            + '尚未形成经核对的研究结论，请查阅完整论文。')


def _has_unverified_molecule_name(query, tool_results):
    observed = [row['smiles'] for item in tool_results
        if item.tool_name in {'property_calculator', 'admet_predictor'} and isinstance(item.data, list)
        for row in item.data if isinstance(row, dict) and isinstance(row.get('smiles'), str) and row['smiles']]
    # Match the whole longer row first (e.g. CCCO followed by CCO). An atom
    # inside one displayed structure is not a name for the next structure.
    pattern = '|'.join(re.escape(s) for s in sorted(set(observed), key=len, reverse=True))
    spans = [match.span() for match in re.finditer(pattern, query)] if pattern else []
    names = re.finditer(
        r'(?:计算|分析|预测|评估|比较|对比|和|与|、)\s*([\u4e00-\u9fffA-Za-z0-9_-]{2,32})\s*[（(][^）)]+[）)]', query)
    labels = []
    for start, _ in spans:
        prefix = query[:start]
        segments = re.split(r'和|与|、|，|,', prefix)
        label = property_comparison._preceding_molecule_label(prefix)
        if not label and len(segments) > 1:
            label = property_comparison._preceding_molecule_label('计算 ' + segments[-1])
        labels.append(label)
    return (any(label and label not in {'分子', '化合物', '结构'}
                and not re.fullmatch(r'[A-Z]\s*的\s*SMILES\s*(?:是|为|[:：=])', label)
                for label in labels)
            or any(match.group(1) not in {'分子', '化合物', '结构'}
                   and not any(start <= match.start(1) and match.end(1) <= end for start, end in spans)
                   for match in names))


_MODEL_HISTORY_CLAIM = re.compile(
    r'\b(?:previous|prior|earlier)\b|\blast\s+(?:run|result|prediction|value|measurement|experiment|calculation|time)\b|上次|上一轮|之前|刚才|'
    r'\b(?:we\s+(?:obtained|measured|calculated|predicted)|you\s+(?:asked|measured|obtained))\b.{0,100}\b(?:was|is|were)\s+[+-]?\d|'
    r'(?:\byour\b|你的|您的).{0,100}(?:pIC50|IC50|活性|数值|预测).{0,100}'
    r'(?:\b(?:was|is|were)\b|是|为|=|[:：])\s*(?:(?:approximately|about|around|roughly|近似|约)\s*)?[+-]?\d', re.I | re.S)
_BIOAVAILABILITY_UNAVAILABLE = ('无法仅凭理化性质或 Lipinski 规则比较具体药物的口服生物利用度；'
    '本次没有可核验的药代比较数据。需要明确比较原形药物还是代谢物，'
    '并核对相应制剂、剂量和口服与静脉给药的药代研究。')


def _matches_candidate_label(evidence, row, subject):
    """A user label must be attached to the same structure in the accepted request."""
    from src.agent.tools.base_tool import BaseMolecularTool
    from src.system.molecular_input_parser import parse_molecular_inputs
    try:
        parsed = parse_molecular_inputs(evidence.get('query') or '', BaseMolecularTool('risk_followup', ''))
    except ValueError:
        parsed = []
    structure = re.escape(parsed[0].smiles) if len(parsed) == 1 else ''
    labeled_structure = (r'(?:预测|分析|计算)\s*' + re.escape(subject) +
        r'\s*(?:（\s*(?:(?i:SMILES)\s*[:：=]\s*)?' + structure + r'\s*）|'
        r'\(\s*(?:(?i:SMILES)\s*[:：=]\s*)?' + structure + r'\s*\)|'
        r'(?i:SMILES)\s*[:：=]\s*' + structure + r'(?=$|[\s，,。；;]))')
    return (len(parsed) == 1 and parsed[0].canonical_smiles == row.get('canonical_smiles')
            and re.search(labeled_structure, evidence['query']) is not None)


def activity_explanation_text(answer, query):
    """Use the same public labels for standalone and mixed activity discussion."""
    if ('classification_regression_consistent' not in query.casefold()
            and not re.search(r'\b(?:true|false)\b', query, re.I)):
        answer = re.sub(
            r'(?P<label>classification_regression_consistent|分类与回归(?:结果)?(?:一致性|一致)|'
            r'(?<!\w)一致性)\s*(?:=|:|：|为|是)\s*(?P<value>true|false)\b',
            lambda match: ('一致性' if match['label'] == '一致性' else '分类与回归结果')
            + '：' + ('一致' if match['value'].casefold() == 'true' else '不一致'), answer, flags=re.I)
    if not re.search(r'\b(?:species|mixed)\b', query, re.I):
        answer = re.sub(r'(?:species|物种(?:范围)?)\s*(?:=|:|：|为|是)\s*mixed\b',
                        '物种：混合物种', answer, flags=re.I)
        answer = re.sub(r'混合物种\s*[（(]\s*mixed\s*[）)]', '混合物种', answer, flags=re.I)
    labels = {'predicted_pIC50': '预测 pIC50', 'activity_probability': '活性分类分数',
              'activity_class': '预测分类', 'model_scope': '模型范围',
              'family_id': '模型家族', 'target_scope': '靶点范围',
              'species': '物种', 'label_threshold': 'pIC50 分类阈值',
              'probability_threshold': '分类分数阈值',
              'classification_regression_consistent': '分类与回归结果一致',
              'experimental_replication_verified': '实验复现已核验',
              'pde-family-mixed-subtypes': 'PDE 家族（混合亚型）',
              'pde-family': 'PDE 家族'}
    labels = {key: value for key, value in labels.items() if key.casefold() not in query.casefold()}
    return re.sub(r'(?<![A-Za-z0-9_-])(?:' + '|'.join(map(re.escape, labels))
                  + r')(?![A-Za-z0-9_-])', lambda match: labels[match[0]], answer) if labels else answer


class WebTurnProjection:
    def __init__(self, query, session_id, history, *, reverse_boundary=None):
        self.query = query
        self.chat_route = None
        self.session_id = session_id
        # Candidate evidence may be distributed across the design turn and a
        # later single-candidate ADMET turn; retain a small bounded window for
        # read-only reconciliation while keeping ordinary history projection
        # compact.
        self.history = deepcopy(history[-8:])
        self.reverse_boundary = reverse_boundary
        self.concept_history = None
        self.concept_question = None
        self.consultation_topic = None
        self.mixed_activity_discussion = False
        self.activity_report = ()
        self.admet_report = ()
        self.mixed_history_query = None
        self.mixed_execution_query = None
        self.mixed_history_view = None
        self.property_calculation_query = None
        self.descriptor_measurement = None
        self.descriptor_repeat_of = None
        self.reviewed_card = None
        self.card_metrics = ()
        self.descriptor_completion_position = None
        self.descriptor_work = None
        self.repeated_batch = None
        self.display_extrema = None  # An empty reviewed list requests values without a winner.
        self.property_bound_question = False
        self.descriptor_fields = {}
        calculation = bound_property_calculation(query)
        if calculation:
            self.property_calculation_query = calculation
            self.property_bound_question = True
        self.comparison_metrics = ()
        self.comparison_order = None
        self.subtraction = None
        self.descriptor_interpretations = ()
        self.descriptor_focus = None
        self.rule_fields = ()
        self.compare_fields = ()
        self.unresolved_display = False
        self.safe_concept_history = None
        self.contextual_property = False
        self.resumed_named_admet = None
        self.batch_admet_endpoints = ()
        self.report_admet_endpoints = None
        self.entry = {'user': query, 'agent_used': False}

    @property
    def oral_interpretation(self):
        return 'oral' in self.descriptor_interpretations or 'oral_choice' in self.descriptor_interpretations

    def bind_chat_route(self, route):
        """Release only the discussion snapshot approved by the read decision."""
        self.chat_route = route
        self.readback_contexts = {}

    def bind_activity_discussion(self, discussion, work):
        self.mixed_activity_discussion = True
        self.mixed_history_query = discussion.strip()
        self.mixed_execution_query = work

    def bind_consultation(self, topic, discussion, work, interpretations=(), focus_metric=None, fields=None, *, enable_tools):
        if topic == 'general_knowledge':
            self.consultation_topic = topic
            self.readback_contexts = {}
            self._retain_acknowledged_results()
            return None
        if topic in ('descriptor_concept', 'descriptor_subjects'):
            if not enable_tools:
                return dict(content='当前工具未启用，本次未计算分子性质。', status='not_calculated')
            self.consultation_topic = topic
            from .compound_descriptor_goal import DescriptorMeasurement
            if isinstance(work, DescriptorMeasurement):
                self.descriptor_measurement = work
                work = work.text
            if topic == 'descriptor_subjects':
                self.property_calculation_query = work
                self.contextual_property = True
                return None
            self.descriptor_interpretations = interpretations
            self.descriptor_focus = focus_metric
            self.descriptor_fields = fields or {}
            if (not interpretations and not fields or 'design' in interpretations
                    or 'concept' in self.descriptor_fields.values()):
                self.concept_question = discussion
            self.property_calculation_query = work
            return None
        oral = topic == 'oral_comparison'
        content = _BIOAVAILABILITY_UNAVAILABLE if oral else _DOCKING_PREPARATION_ADVICE
        if not work:
            return dict(content=content, status='not_calculated' if oral else 'partial')
        if not enable_tools:
            return dict(content=content + '\n\n当前工具未启用，本次未计算分子性质。', status='partial')
        self.consultation_topic = topic
        self.mixed_execution_query = work
        self.mixed_history_query = discussion
        self.mixed_history_view = dict(content=content, status='not_calculated' if oral else 'completed')
        return None

    def rejected_property(self, operation):
        """Keep only the failed calculation, plus an already resolved limitation if present."""
        from src.agent.scientific_session.web_requirements import named_analysis_tools
        if not self.session_id or named_analysis_tools(operation) != ('property_calculator',):
            return None
        request = dict(session_id=self.session_id, operation=operation)
        if operation == self.query:
            return request
        if operation == self.mixed_execution_query and self.consultation_topic == 'oral_comparison':
            return dict(request, prior=self.mixed_history_query)
        return None

    @cached_property
    def rejected_request(self):
        previous = self.history[-1] if self.history else {}
        request = previous.get('rejected_property')
        if isinstance(request, dict) and self.session_id and request.get('session_id') == self.session_id:
            return request
        return None

    def property_correction(self):
        if self.execution_query() == self.query:
            return property_comparison.property_correction(self.query, self.history[-1], for_review=True)
        return None

    def resume_property(self, operation):
        request = self.rejected_request
        self.contextual_property = True
        if request.get('prior'):
            self.bind_consultation('oral_comparison', request['prior'], operation, enable_tools=True)
        else:
            self.property_calculation_query = operation

    def bind_concept_history(self, concept, view, record=None):
        if record is not None:
            self.entry.update({k: v for k, v in record.entry.items() if k not in ('user', 'agent_used')})
        self.concept_history = (concept, view)
        self.readback_contexts = {}

    def execution_query(self):
        if self.concept_history is not None:
            return self.concept_history[0]
        if self.resumed_named_admet is not None:
            self.contextual_property = True
            return self.resumed_named_admet
        if self.mixed_execution_query is not None:
            return self.mixed_execution_query
        if self.property_calculation_query is not None:
            return self.property_calculation_query
        return self.query

    @cached_property
    def activity_table(self):
        """Use the same verified rows for a structured read and for discussion."""
        from src.agent.activity_evidence_inspection import valid_inspection_evidence
        previous = self.history[-1] if self.history else {}
        record = previous.get('activity_evidence')
        if (not isinstance(record, dict) or not self.session_id
                or record.get('session_id') != self.session_id or not record.get('trace_id')):
            return None
        if 'prediction_input' in record and not evidence_followup.rechecked_activity_evidence(record, self.session_id):
            return None
        observations = record.get('observations')
        smiles = record.get('smiles')
        if (not isinstance(observations, list) or len(observations) != 1 or not smiles
                or not valid_inspection_evidence(record) or not evidence_followup._accepted(observations[0])):
            return None
        # A displayed spelling may differ from its canonical evidence key.
        visible = previous.get('activity_display_order', smiles)
        rows = evidence_followup._aligned_rows(observations[0], smiles)
        if not isinstance(visible, list) or not rows:
            return None
        order = [evidence_followup._canonical(s) for s in visible]
        ranking = previous.get('activity_ranking')
        spec = previous.get('activity_filter')
        if spec is not None:
            literal = spec.get('literal') if isinstance(spec, dict) else None
            if not isinstance(literal, str) or ranking not in (None, *ACTIVITY_RANKINGS):
                return None
            condition = ActivityFilter.bind(spec, activity_literals(literal))
            if not condition:
                return None
            eligible, _ = evidence_followup.activity_groups(smiles, rows)
            selected = evidence_followup.activity_selection(eligible, ACTIVITY_RANKINGS.get(ranking), condition)
            if order != [evidence_followup._canonical(r['smiles']) for r in selected]:
                return None
        elif set(order) != set(smiles) or len(order) != len(smiles):
            return None
        return {'rows': order, 'selected_position': previous.get('activity_position'),
                **({'previous_filter': dict(spec)} if spec else {}),
                **({'previous_order': ranking} if ranking in tuple(ACTIVITY_RANKINGS) else {}),
                'previous_conversion': previous.get('activity_conversion'),
                'targets': list(dict.fromkeys(row['requested_target'] for row in observations[0]['data']))}

    @cached_property
    def readback_contexts(self):
        """Server-side facts available for review. A declared topic is not a read decision."""
        if self.concept_history is not None or self.chat_route:
            return {}
        contexts = {'prior_target_context': self.model_target_context(),
                    'prior_candidate_context': self.model_candidate_context(),
                    'prior_activity_context': self.model_activity_context() if self.activity_table else None}
        return {key: value for key, value in contexts.items() if value is not None}

    def model_target_context(self):
        """Project accepted socket-local retrieval facts for ordinary explanations."""
        if self.chat_route:
            return None
        evidence = self.history[-1].get('target_structure_evidence') if self.history else None
        if (not isinstance(evidence, dict) or not self.session_id
                or evidence.get('session_id') != self.session_id or not evidence.get('trace_id')):
            return None
        fields = ('structure_id', 'target', 'uniprot_id', 'resolution', 'ligand_ids')
        statuses = {'retrieved': '已检索元数据；结构与准备状态尚未检查',
                    'stale': '记录已过期，需要重新检索', 'unverified': '本地记录尚未核验'}
        context = {'scope': 'last_target_lookup_metadata', 'structures': [
            {**{key: deepcopy(row[key]) for key in fields if key in row},
             '核验状态': statuses.get(row.get('record_status'), statuses['unverified'])}
            for row in evidence['structures']]}
        if evidence.get('selected_structure_id'):
            context['selected_structure_id'] = evidence['selected_structure_id']
        return context

    def implicit_records(self):
        """Offer current verified records for a free-form discussion without resolving its subject."""
        if self.chat_route or self.concept_history or self.consultation_topic == 'general_knowledge':
            return {}
        records = self.readback_contexts.copy()
        if 'prior_candidate_context' not in records:
            descriptors = property_comparison.descriptor_context(self.history, self.session_id)
            batch = descriptors.get('batch_property_evidence')
            single = descriptors.get('property_evidence')
            rows = batch['rows'] if batch else [single] if single else []
            if rows:
                candidate = {'scope': 'last_descriptor_observations', 'candidates': [
                    {'canonical_smiles': row.get('canonical_smiles') or row['smiles'],
                     'properties': {key: row[key] for key in ('logp', 'molecular_weight', 'hba', 'hbd')
                                    if row.get(key) is not None}} for row in rows]}
                from .displayed_science import selected_descriptor_position
                if single and (not batch or selected_descriptor_position(descriptors, [row['smiles'] for row in rows])):
                    candidate['selected_smiles'] = single['canonical_smiles']
                records['prior_candidate_context'] = candidate
        return records

    def model_candidate_context(self):
        """Project accepted calculation/prediction facts for ordinary explanations."""
        if self.chat_route or self.concept_history is not None:
            return None
        evidence = self.history[-1].get('candidate_evidence') if self.history else None
        if (not isinstance(evidence, dict) or not self.session_id
                or evidence.get('session_id') != self.session_id or not evidence.get('trace_id')):
            return None
        from .decision_chat import _requested_admet_endpoints
        focus = evidence.get('read_focus', {}).get('endpoints')
        requested = {name.casefold() for name in (focus or _requested_admet_endpoints(evidence.get('query')))}
        rows = []
        for candidate in evidence['candidates']:
            row = {key: deepcopy(candidate[key]) for key in
                   ('canonical_smiles', 'properties', 'baseline_rank') if key in candidate}
            if 'admet' in candidate:
                admet = candidate['admet']
                row['admet'] = {
                    'endpoints': {name: deepcopy(value) for name, value in admet.get('endpoints', {}).items()
                                  if not requested or name.casefold() in requested},
                    'invalid_endpoints': [name for name in admet.get('invalid_endpoints', [])
                                          if not requested or name.casefold() in requested]}
            rows.append(row)
        context = {'scope': 'last_candidate_observations', 'candidates': rows}
        from src.agent.admet_readback import admet_read_catalog
        catalog = admet_read_catalog(evidence, self.session_id)
        if catalog:
            context['admet_reads'] = {key: catalog[key] for key in ('endpoints', 'focus', 'previous_operation', 'risk_positions')
                                      if key in catalog}
        return context

    def model_activity_context(self):
        """Keep accepted activity scope and disagreements attached to their rows."""
        if self.chat_route or self.concept_history is not None:
            return None
        evidence = self.history[-1].get('activity_evidence') if self.history else None
        if (not isinstance(evidence, dict) or not self.session_id
                or evidence.get('session_id') != self.session_id or not evidence.get('trace_id')):
            return None
        if 'prediction_input' in evidence and self.activity_table is None:
            return None
        from .decision_chat import _display_prediction_value
        rows = []
        for prediction in evidence['observations'][0]['data']:
            row = {key: deepcopy(prediction[key]) for key in (
                'smiles', 'requested_target', 'family_id', 'status', 'execution_status',
                'activity_class', 'activity_probability', 'predicted_pIC50', 'units',
                'label_threshold', 'probability_threshold', 'classification_regression_consistent',
                'errors', 'warnings') if key in prediction}
            row['display_values'] = {key: _display_prediction_value(row[key])
                                     for key in ('activity_probability', 'predicted_pIC50')
                                     if row.get(key) is not None}
            provenance = prediction.get('provenance') or {}
            scope = provenance.get('scope', {})
            # Training-asset provenance is not the origin of this prediction.
            row['model_scope'] = {key: deepcopy(scope[key]) for key in ('target_scope', 'species') if key in scope}
            row['models'] = {
                task: {key: deepcopy(model[key]) for key in ('model_id', 'task_type', 'endpoint', 'units')
                       if key in model}
                for task, model in provenance.get('models', {}).items()
                if task in ('classification', 'regression')}
            rows.append(row)
        context = {'scope': 'last_activity_observations', 'predictions': rows}
        previous = self.history[-1]
        order = previous.get('activity_display_order')
        if order is not None:
            context['display_order'] = list(order)
            position = previous.get('activity_position')
            if position is not None and 1 <= position <= len(order):
                context['selected_smiles'] = order[position - 1]
        return context

    @cached_property
    def separate_operation(self):
        from .result_readback import additional_operation
        return bool(self.history and additional_operation(self.query, for_review=True))

    def _store_candidate_evidence(self, evidence):
        from src.agent.candidate_evidence_followup import bind_ranking_review
        if self.history:
            bind_ranking_review(self.history[-1].get('candidate_evidence'), evidence, self.session_id)
        self.entry['candidate_evidence'] = evidence

    def _prior_candidate_rows(self):
        record = self.history[-1].get('candidate_evidence') if self.history else None
        if not isinstance(record, dict) or record.get('session_id') != self.session_id:
            return {}, []
        rows = record.get('candidates')
        return record, rows if isinstance(rows, list) else []

    def admet_read_result(self, read, *, query=None, prior_content=None):
        if 'field' not in read:
            return self._clarify_admet_read('请说明要查看的候选、ADMET 端点和所需结果。')
        return self.read_admet(read['field'], read['endpoints'], read['positions'], query=query,
                               pronoun_ref=read.get('pronoun_ref'), order_column=read.get('_order_column'),
                               full_precision=read.get('full_precision', False), values_only=read.get('values_only', False),
                               prior_content=prior_content, minuend=read.get('minuend'), subtrahend=read.get('subtrahend'),
                               include_explanation=read.get('include_explanation', False),
                               source_display=read.get('_source_display'),
                               judgment=read.get('judgment'), directions=read.get('directions'),
                               endpoint_refs=read.get('endpoint_refs'), inference=read.get('inference'),
                               subject_ref=read.get('subject_ref') or None, cutoff_ref=read.get('cutoff_ref') or None)

    def _clarify_admet_read(self, message):
        evidence, rows = self._prior_candidate_rows()
        if rows:
            self.entry['candidate_evidence'] = deepcopy(evidence)
        return {'content': message, 'status': 'partial', 'awaiting_admet_clarification': True}

    def read_admet(self, operation, endpoints, positions, *, minuend=None, subtrahend=None,
                   include_explanation=False, query=None, judgment=None, directions=None,
                   endpoint_refs=None, source_display=None, inference=None, subject_ref=None, cutoff_ref=None,
                   pronoun_ref=None, order_column=None, values_only=False, full_precision=False,
                   prior_content=None):
        from src.agent.admet_readback import (
            ENDPOINT_ALIASES, EXTREMA, PAIR_DIFFERENCES, PRIORITY_READS, admet_read_catalog,
            bind_admet_endpoints, default_pair_order, read_admet_evidence,
            SUMMARY_FIELDS, endpoint_quotes, score_references, screening_references,
        )
        from src.agent.candidate_evidence_followup import _canonical
        from src.agent.contracts.displayed_row import descriptor_positions, separate_row_subtraction
        from src.agent.planning.request_parsing import positive_intent_text
        from .result_readback import table_subjects
        from .decision_request import DecisionAdmissionError
        evidence, rows = self._prior_candidate_rows()
        query = self.query if query is None else query
        positive = positive_intent_text(query)
        if judgment is not None and (not judgment or judgment not in query):
            return self._clarify_admet_read('请确认希望根据当前预测判断的实际结局。')
        if re.search(r'(?:重新|再做|重跑|重做|再)\s*(?:一次)?\s*(?:预测|评估)|'
                     r'\b(?:rerun|repredict|predict again)\b', positive, re.I):
            return {'content': '当前操作只能读取已有预测，本次尚未执行新的预测。', 'status': 'not_calculated'}
        catalog = admet_read_catalog(evidence, self.session_id)
        focus = catalog['focus'] if catalog else {}
        display_query, literal = query, None
        if operation == 'subtract':
            try:
                display_query, literal = separate_row_subtraction(positive, len(rows))
            except ValueError as exc:
                if str(exc) == 'multiple_subtraction_directions':
                    return self._clarify_admet_read('这些端点要求的求差方向不同，请按同一方向分开提问。')
                return self._clarify_admet_read('请核对算式中的候选编号。')
        try:
            named_positions = descriptor_positions(display_query, len(rows))
            structures = table_subjects(positive, catalog, pronoun_ref=pronoun_ref)
            from src.agent.tools.molecular_input import _MARKER
            if not structures and _MARKER.search(positive):
                return self._clarify_admet_read('请确认标注的 SMILES 对应本批哪个候选。')
            named = [_canonical(subject) for subject in structures]
        except (ValueError, DecisionAdmissionError):
            return self._clarify_admet_read('请确认要读取的候选编号。')
        # A copied column ID or SMILES is not an additional compound name.
        # Bind both through the normal column and structure checks below.
        if subject_ref in structures or (subject_ref and catalog and subject_ref in positive
                and subject_ref in endpoints and subject_ref in catalog['endpoints']):
            subject_ref = None
        if subject_ref is not None and (subject_ref not in positive or len(rows) != 1
                or not _matches_candidate_label(evidence, rows[0], subject_ref)):
            return self._clarify_admet_read('无法确认该名称对应上一轮的预测结构，请核对分子。')
        explicit_rows = named_positions
        if named:
            display = [row['canonical_smiles'] for row in rows]
            if any(subject not in display for subject in named):
                return {'content': '本批 ADMET 记录中没有所指定的结构。', 'status': 'not_calculated'}
            named_rows = [display.index(subject) + 1 for subject in named]
            if named_positions and named_rows != named_positions:
                return self._clarify_admet_read('所给结构与候选编号不一致，请核对。')
            explicit_rows = named_rows
        if literal:
            minuend, subtrahend = literal
            positions = list(dict.fromkeys(explicit_rows or positions))
            if len(positions) == 1 and positions[0] in literal:
                positions.extend(row for row in literal if row not in positions)
        if operation in PAIR_DIFFERENCES:
            # Keep display order independent of arithmetic roles.
            if not positions:
                positions = default_pair_order(operation, len(rows), minuend, subtrahend, explicit_rows)
            if any(position not in positions for position in explicit_rows):
                return self._clarify_admet_read('请核对要相减的两个候选及其顺序。')
        elif explicit_rows and (named or operation != 'compare' or len(explicit_rows) > 1):
            positions = explicit_rows
        unresolved = []
        if catalog and operation == 'assess_outcome' and judgment is None:
            explicit, _, _ = bind_admet_endpoints(catalog['endpoints'], [], query, positive, {}, '', None)
            if not endpoints and len(explicit) == 1:
                endpoints = explicit
            chosen = {ENDPOINT_ALIASES.get(name.casefold(), name).casefold() for name in endpoints or ()}
            if not explicit or chosen != {name.casefold() for name in explicit}:
                return self._clarify_admet_read('请确认用于判断实际效果的预测指标。')
        if operation in SUMMARY_FIELDS:
            if operation == 'risk_flags' and score_references(positive):
                return self._clarify_admet_read('风险摘要无法核对引用的分数，请指定要查看的端点。')
        elif not endpoints and operation != 'model_source':
            endpoints = focus.get('endpoints', [])
        if catalog and operation not in SUMMARY_FIELDS:
            identifiers = catalog['endpoints']
            if inference or judgment:
                # Also recognize explicitly named but unpublished IDs. The
                # installed schema supplies spelling only, never observations.
                from src.admet.backend import prediction_endpoint_ids
                identifiers = [*prediction_endpoint_ids(None), *identifiers]
            # An outcome can name the very risk under discussion. Its words
            # neither introduce a new column nor negate the existing focus.
            basis_query = query.replace(judgment, '') if judgment and endpoints == focus.get('endpoints') else query
            # A correction may negate the order while still naming the column.
            # The independent order review can restore that one literal column only.
            column_text = basis_query if order_column and endpoints == [order_column] else positive
            endpoints, unresolved, directions = bind_admet_endpoints(
                identifiers, endpoints, basis_query, column_text, endpoint_refs or {}, judgment, directions)
            if operation == 'assess_outcome' and judgment is None:
                judgment = query.rstrip('？?。') if len(query) <= 180 else '所问的实际效果'
        leaders = focus.get('leading_positions')
        if leaders and not explicit_rows and len(positions) <= 1 and (inference or operation == 'assess_outcome'):
            if len(leaders) != 1:
                return self._clarify_admet_read('上一轮有并列候选，请指定要查看的编号或结构。')
            positions = leaders
        elif not positions and operation not in ('compare', *EXTREMA, *PRIORITY_READS):
            positions = focus.get('positions', [])
        quoted_values = None
        if operation in ('explain', 'value', 'assess_outcome') and endpoints:
            try:
                quoted_values = endpoint_quotes(positive, endpoints)
            except ValueError as exc:
                return self._clarify_admet_read(str(exc))
            if quoted_values and len(positions or rows) > 1:
                return self._clarify_admet_read('请分别确认引用数值对应的候选和端点。')
        screening_refs = None
        if inference:
            if catalog:
                # A deictic reference must be grounded in the earlier focus or the
                # explicit endpoint of the original request, not a guessed column.
                def mentioned(text):
                    return bind_admet_endpoints(catalog['endpoints'], [], text, text, {}, None, None)[0]
                if not mentioned(positive) and not endpoint_refs:
                    prior = focus.get('endpoints') or mentioned(evidence.get('query') or '')
                    if len(prior) != 1 or prior != endpoints:
                        return self._clarify_admet_read('请确认要解释哪个端点的筛查结果。')
            try:
                screening_refs = screening_references(positive, len(rows), positions, endpoints, cutoff_ref)
            except ValueError as exc:
                return self._clarify_admet_read(str(exc))
        answer = read_admet_evidence(evidence, self.session_id, operation=operation,
                                     endpoints=endpoints, positions=positions, minuend=minuend, subtrahend=subtrahend,
                                     quoted_values=quoted_values, include_explanation=include_explanation,
                                     full_precision=full_precision, values_only=values_only,
                                     source_display=source_display,
                                     judgment=judgment, directions=directions, inference=inference,
                                     prior_content=prior_content, screening_refs=screening_refs)
        if answer.pop('disputed_score', False) and named:
            # An explicit structure/score pair failed verification. Retain
            # the evidence for a correction without claiming a new result.
            answer.update(status='not_calculated', content='引用数值与上一轮记录不一致，请核对上一轮结果。')
        if subject_ref and answer['status'] == 'completed':
            answer['content'] += ' ' + UNVERIFIED_NAME_WARNING
        if answer['status'] == 'needs_clarification':
            return self._clarify_admet_read(answer['content'])
        if unresolved:
            answer['content'] += '\n请核对是否还要使用这些指标：' + '、'.join(unresolved) + '。'
            answer['status'] = 'partial'
        leaders = answer.pop('leading_positions', None)
        if answer.pop('reused_evidence', None) is not None:
            record = deepcopy(evidence)
            record.pop('source_view', None)
            if source_display and answer['status'] == 'completed':
                record['source_view'] = dict(show=source_display, positions=positions or list(range(1, len(rows) + 1)))
            if operation == 'model_source':
                self.entry['candidate_evidence'] = record
                return answer
            if leaders and operation in EXTREMA:
                positions = leaders
            record['read_focus'] = {'positions': positions or list(range(1, len(rows) + 1)),
                                    'endpoints': endpoints}
            if leaders:
                record['read_focus']['leading_positions'] = leaders
            if leaders or operation in (*PAIR_DIFFERENCES, 'screening'):
                record['read_focus']['field'] = operation
            if (directions and operation in ('compare', *PRIORITY_READS)
                    and answer['status'] == 'completed' and all(d in ('higher', 'lower') for d in directions)):
                record['read_focus'].update(field=operation, directions=list(directions))
            if operation == 'subtract':
                record['read_focus'].update(minuend=minuend, subtrahend=subtrahend)
            self.entry['candidate_evidence'] = record
        return answer

    def followup(self, *, enable_tools):
        if self.mixed_activity_discussion:
            return None
        from src.literature.model_sources import model_source_followup
        source_followup = model_source_followup(self.query, self.session_id, self.history,
                                                enable_tools=enable_tools)
        if source_followup is not None:
            prior = source_followup.pop('reused_evidence', None)
            if prior is not None:
                self.entry['candidate_evidence'] = deepcopy(prior)
            source_record = source_followup.pop('source_record', None)
            if source_record is not None:
                self.entry['model_source_evidence'] = {'session_id': self.session_id, **source_record}
            return source_followup
        from src.agent.planning.request_parsing import positive_intent_text
        positive = positive_intent_text(self.query)
        previous = self.history[-1] if self.history else None
        offer = pmid_offer(self.query, positive, previous_fulltext=(
            isinstance(previous, dict) and 'literature_fulltext' in previous))
        return offer or self.other_followup(enable_tools=enable_tools, positive=positive)

    def other_followup(self, *, enable_tools, positive):
        previous = self.history[-1] if self.history else None
        papers = displayed_papers(previous, self.session_id) if previous else None
        if PAPER_ORDINAL.search(self.query):
            if previous and ('literature_research' in previous or 'literature_evidence' in previous) and not papers:
                # Reject a stale pointer without disclosing its contents.
                return {'unavailable_source': 'papers', 'status': 'partial',
                        'content': '缺少本会话可核对的文献列表，请先检索文献。'}
            return None  # Pi distinguishes a paper reference from a numbered writing task.
        # Let Pi distinguish a local read from a new search before checking
        # search permissions. A published list remains readable with tools off.
        if not papers or not papers.get('candidates'):
            literature_offer = self.literature_search_offer(enable_tools, positive)
            if literature_offer:
                return literature_offer
        if self.concept_history is not None:
            return None  # The concept still needs an ordinary model response.
        previous_rank = self.history[-1].get('reverse_target_evidence') if self.history else None
        if previous_rank and previous_rank.get('session_id') != self.session_id:
            from src.agent.routing.reverse_request import reverse_prediction_candidate, requested_reverse_count
            if requested_reverse_count(self.query, targets_only=True) and not reverse_prediction_candidate(self.query):
                return {'content': '无法核对本会话的上一轮排名证据。', 'status': 'partial'}
        from src.agent.target_structure_followup import structure_followup
        structure_view = structure_followup(self.query, self.history, self.session_id, enable_tools=enable_tools)
        if structure_view is not None:
            if structure_view.get('evidence') is not None:
                self.entry['target_structure_evidence'] = structure_view['evidence']
            if structure_view.get('function_evidence') is not None:
                self.entry['target_function_evidence'] = structure_view['function_evidence']
            return {'content': structure_view['content'], 'status': structure_view['status']}
        from .result_readback import rank_reference_problem
        problem = rank_reference_problem(self.query, previous_rank, session_id=self.session_id,
                                         boundary=self.reverse_boundary)
        if problem:
            return problem
        if self.history and self.history[-1].get('activity_conversion'):
            from src.agent.activity_evidence_inspection import batch_reply_position
            from .displayed_science import read_displayed
            last = self.history[-1]
            position = batch_reply_position(self.query, last.get('activity_position'),
                                            choices=last.get('activity_display_order', ()))
            if position is not None:
                return read_displayed(self, dict(source='activity', operation='conversion', positions=[position],
                                                unit='previous', scope='existing', remaining=''))
        # A no-rerun constraint on an existing candidate table does not
        # settle a separate task. Leave the entire turn to Pi's read review.
        if self.separate_operation and self._prior_candidate_rows()[1]:
            return None
        # A question about prediction reliability can refer to this ADMET
        # table. Let Pi inspect it before the missing-activity fallback.
        if previous and not previous.get('activity_evidence') and previous.get('candidate_evidence'):
            from src.agent.admet_readback import admet_read_catalog
            if admet_read_catalog(previous['candidate_evidence'], self.session_id):
                return None
        view = evidence_followup.followup_answer(self.query, self.history, self.session_id)
        if view is not None:
            if view.get('activity_evidence') is not None:
                self.entry['activity_evidence'] = deepcopy(view['activity_evidence'])
                order = view.get('activity_display_order')
                if order is None and self.history:
                    order = self.history[-1].get('activity_display_order')
                    if self.activity_table:
                        for key in ('activity_ranking', 'activity_filter'):
                            if key in self.history[-1]:
                                self.entry[key] = self.history[-1][key]
                if order is not None:
                    self.entry['activity_display_order'] = list(order)
                for key in ('activity_position', 'activity_conversion', 'activity_brief'):
                    if view.get(key) is not None:
                        self.entry[key] = view[key]
            response = {'content': view['final_answer'],
                        'summary_content': view.get('summary_answer', view['final_answer']),
                        'status': view['status']}
            if view.get('unavailable_source'):
                response['unavailable_source'] = view['unavailable_source']
            if (enable_tools and view['status'] == 'not_calculated'
                    and not (previous and previous.get('activity_evidence'))):
                from src.agent.activity_evidence_inspection import rerun_prohibited
                from src.agent.contracts.concept_request import computation_restricted
                from src.agent.planning.request_parsing import request_clauses
                from .default_tool_selection import activity_input_subjects
                # A complete literal prediction may coexist with a past instruction.
                # Keep the missing-evidence response for actual reads and global bans.
                if (rerun_prohibited(self.query) and not computation_restricted(self.query)
                        and len(request_clauses(self.query)) > 1 and activity_input_subjects(self.query)):
                    response['review_activity'] = True
            return response
        return None

    def keyword_search(self, keywords, *, enable_tools):
        """Run only the verified, literal list request. Preserve the published order for follow-ups."""
        if not enable_tools:
            return {'content': '当前工具未启用，本次未检索文献。', 'status': 'not_calculated'}
        from src.literature.research import literal_keywords
        if not literal_keywords(self.query, keywords):
            return {'content': '未能核对原始检索词，本次未检索文献。', 'status': 'not_calculated'}
        from src.literature.europe_pmc import EuropePMCClient
        from src.target_search.remote_clients import BoundedJsonClient, RemoteSourceError
        try:
            with BoundedJsonClient(operation_timeout=15, timeout=(3, 7), max_attempts=2) as http:
                result = EuropePMCClient(http).search(keywords)
        except RemoteSourceError as exc:
            if exc.code == 'invalid_request':
                return {'content': f'检索式无效，请将关键词缩短到 {EuropePMCClient.MAX_QUERY_LENGTH} 个字符以内再试。',
                        'status': 'not_calculated'}
            return {'content': '文献检索暂不可用，请稍后重试。', 'status': 'partial'}
        from src.system.scientific_public_data import public_scientific_data
        from src.literature.summary_evidence import prepare_abstract
        lines = [f"Europe PMC 返回 {result['hit_count']} 条匹配记录，以下为已返回的 PubMed 条目："]
        stored = []
        for index, article in enumerate(result['articles'], 1):
            title = article['title']
            if public_scientific_data(title)[1]:
                title = f"PubMed {article['pmid']}（标题请查看原文）"
            title = html.escape(title).replace('[', '［').replace(']', '］').replace('`', r'\`')
            year = article['year'] or '年份未返回'
            kinds = '、'.join(html.escape(value).replace('[', '［').replace(']', '］').replace('`', r'\`')
                             for value in article['publication_types']) or '类型未返回'
            if public_scientific_data(kinds)[1]:
                kinds = '类型请查看原文'
            lines.append(f"{index}. [{title}]({article['url']})（{year}；{kinds}）")
            stored.append({'pmid': article['pmid'], 'title': title, 'year': year, 'types': kinds,
                           'summary_source': prepare_abstract(article)})
        if not result['articles']:
            lines.append('本次未返回可核验的 PubMed 条目。')
        self.entry['literature_evidence'] = {'session_id': self.session_id, 'articles': stored}
        lines.append('检索匹配不代表文章支持某个具体结论；需核对研究类型、内容及实验条件。')
        return {'content': '\n'.join(lines), 'status': 'completed'}

    def literature_search_offer(self, enable_tools, positive):
        # This advertises an available capability. Only Pi's validated search proposal starts retrieval.
        if not re.search(r'文献|论文|期刊|同行评审|一手证据|原始研究|'
                         r'\b(?:literature|papers?|publications?|peer.reviewed|primary studies|PubMed|Europe PMC)\b',
                         positive, re.I):
            return None
        from .result_readback import additional_operation
        if additional_operation(self.query):
            return None
        if not enable_tools:
            return {'content': '当前工具未启用，本次未检索文献。', 'status': 'not_calculated'}
        return {'content': '文献证据暂不可用，本次未生成有来源的结论。', 'status': 'partial',
                'research_question': self.query}

    @cached_property
    def fulltext_context(self):
        from src.system.redaction import contains_secret_material
        previous = self.history[-1] if self.history else {}
        evidence = previous.get('literature_fulltext')
        if (not isinstance(evidence, dict) or not self.session_id or evidence.get('session_id') != self.session_id
                or not isinstance(evidence.get('pmid'), str) or not re.fullmatch(r'[1-9][0-9]{0,11}', evidence['pmid'])
                or not isinstance(evidence.get('pmcid'), str) or not re.fullmatch(r'PMC[1-9][0-9]{0,11}', evidence['pmcid'])
                or not isinstance(evidence.get('passages'), list) or not evidence['passages']):
            return None
        origin = evidence.get('source_question') or previous.get('user')
        if not isinstance(origin, str) or not origin or contains_secret_material(origin):
            return None
        return evidence, origin

    def pmid_fulltext(self, pmid, *, view, fetch):
        # Stored fingerprints can verify retrieved passages, but cannot replace their text.
        if not fetch:
            return {'content': '当前未启用外部检索，无法核对开放全文。', 'status': 'partial'}
        if pmid == 'previous':
            if not self.fulltext_context:
                return {'content': '缺少本会话可核对的全文证据或原始问题，请先检索论文全文。', 'status': 'partial'}
            evidence, origin = self.fulltext_context
            return {'content': '全文证据暂不可用，尚未核对正文。', 'status': 'partial',
                    'fulltext_pmid': evidence['pmid'], 'fulltext_question': origin + '\n当前追问：' + self.query,
                    'fulltext_source_question': origin, 'fulltext_previous': deepcopy(evidence),
                    'fulltext_view': view}
        return {'content': '开放全文暂不可用，尚未核对正文。', 'status': 'partial',
                'fulltext_pmid': pmid, 'fulltext_question': self.query}

    def pmid_abstract(self, pmid, *, metadata, fetch):
        evidence = displayed_papers(self.history[-1], self.session_id) if self.history else None
        source = verified_abstract(evidence, pmid) if evidence else None
        if source or evidence and any(row['pmid'] == pmid for row in evidence.get('candidates', [])):
            self.entry['literature_research'] = deepcopy(evidence)
        if source and (not metadata or not fetch):
            content = research_abstract_message(source, self.query)
            if metadata:
                content += '\n\n本次仅使用已有摘要，未另行核对题目或 DOI。'
            return {'content': content, 'status': 'partial',
                    'research_summary_source': source, 'source_research_question': self.query}
        if not fetch:
            return {'content': '当前未启用外部检索，已有记录不足以核对所需摘要或题录。', 'status': 'partial'}
        return {'content': '文献检索暂不可用，尚未核对摘要。', 'status': 'partial',
                'research_lookup_pmid': pmid, 'source_research_question': self.query,
                'research_metadata_requested': metadata}

    def paper_view(self, index, *, field, fetch=False, refresh=False):
        evidence = displayed_papers(self.history[-1], self.session_id) if self.history else None
        if evidence is None:
            return {'content': '缺少本会话可核对的文献列表，请先检索文献。', 'status': 'partial'}
        candidates = evidence.get('candidates', [])
        if not isinstance(candidates, list) or not 1 <= index <= len(candidates):
            return {'content': '上一轮没有对应序号的文献，请检查列表。', 'status': 'partial'}
        candidate = candidates[index - 1]
        pmid = candidate['pmid']
        self.entry['literature_research'] = deepcopy(evidence)
        valid_pmid = isinstance(pmid, str) and re.fullmatch(r'[1-9][0-9]{0,11}', pmid)
        publication = candidate.get('types')
        if publication:
            title = candidate['title']
            if valid_pmid:
                title = f'[{title}](https://pubmed.ncbi.nlm.nih.gov/{pmid}/)'
            title += f"（{candidate.get('year') or '年份未返回'}；{publication}）"
        else:
            title = html.escape(candidate['title']).replace('[', '［').replace(']', '］').replace('`', r'\`')
            if candidate.get('year'):
                title += f"（{html.escape(str(candidate['year']))}）"
        heading = f'第 {index} 篇：{title}（PMID {pmid}）。'
        if field == 'citation':
            return {'content': heading, 'status': 'completed'}
        source = verified_abstract(evidence, pmid)
        if refresh or not source:
            if fetch and valid_pmid:
                return {'content': f'正在核对第 {index} 篇的摘要。', 'status': 'partial',
                        'research_lookup_pmid': pmid, 'source_research_question': self.query}
            return {'content': heading + '摘要不可用，尚未生成研究结论。', 'status': 'partial'}
        excerpt = ' '.join(source['abstract'].split()[:25])[:250]
        safe = html.escape(excerpt).replace('[', '［').replace(']', '］').replace('`', r'\`')
        content = heading + '\n\n摘要摘录：' + safe + ' 本次未自动总结全文。'
        return {'content': content, 'status': 'partial',
                'summary_source': source, 'summary_heading': heading,
                'research_summary_source': source, 'source_research_question': self.query}

    def _retain_activity_selection(self):
        previous = self.history[-1]
        for key in ACTIVITY_VIEW_FIELDS:
            if key in previous:
                self.entry[key] = previous[key]

    def _retain_target_lookup(self):
        self.entry.update(target_facts(self.history[-1], self.session_id))

    @staticmethod
    def connection_facts(history, session_id):
        """User-supplied measurements stay on this socket, outside durable research pointers."""
        from .activity_quantity import prior_assay, retain_assay
        facts = WebTurnProjection.readback_facts(history, session_id)
        retain_assay(facts, prior_assay(history, session_id), session_id)
        return facts

    def _retain_acknowledged_results(self):
        """Keep accepted facts from this connection; pending actions belong to their original turn."""
        self.entry.update(self.connection_facts(self.history, self.session_id))
        if self.history:
            previous = self.history[-1]
            pair = previous.get('descriptor_pair')
            if self.chat_route == 'acknowledge' and pair and pair['binding'][0] == self.session_id:
                self.entry['descriptor_pair'] = deepcopy(pair)
            for key in ('literature_research', 'literature_evidence', 'reverse_target_evidence'):
                record = previous.get(key)
                if isinstance(record, dict) and record.get('session_id') == self.session_id:
                    self.entry[key] = deepcopy(record)
            cached = previous.get('ranked_structure_record')
            if (isinstance(cached, dict) and self.entry.get('reverse_target_evidence')
                    and cached.get('ranked_record', {}).get('context') == self.entry['reverse_target_evidence']):
                self.entry['ranked_structure_record'] = deepcopy(cached)

    @staticmethod
    def readback_facts(history, session_id):
        """Project published facts and selection state, excluding pending decisions and permissions."""
        if not session_id or not history:
            return {}
        previous = history[-1]
        facts = target_facts(previous, session_id)
        descriptors = property_comparison.descriptor_context(history, session_id)
        if descriptors:
            facts['descriptor_carry'] = descriptors
        for key, fields in (
            ('activity_evidence', ('session_id', 'trace_id', 'query', 'smiles', 'observations', 'prediction_input')),
            ('candidate_evidence', ('session_id', 'trace_id', 'query', 'candidates', 'generated_order', 'read_focus', 'source_view', 'ranking_review')),
        ):
            record = previous.get(key)
            if isinstance(record, dict) and record.get('session_id') == session_id:
                facts[key] = {field: record[field] for field in fields if field in record}
        extreme = previous.get('descriptor_extreme')
        if extreme and extreme['binding'][0] == session_id and (descriptors or 'candidate_evidence' in facts):
            facts['descriptor_extreme'] = deepcopy(extreme)
        if 'activity_evidence' in facts:
            facts.update({key: previous[key] for key in ACTIVITY_VIEW_FIELDS if key in previous})
        return facts

    def capture(self, result, *, context, reverse_count=10, reverse_restricted=False):
        from src.agent.tools.target_observation import requested_target_fields
        target_fields = (requested_target_fields(self.query, getattr(context, 'metadata', {}))
                         if any(item.tool_name == 'target_database_search' for item in result.tool_results)
                         else ())
        view = self._capture(result, context=context, target_fields=target_fields, reverse_count=reverse_count,
                             reverse_restricted=reverse_restricted)
        selected_tool = getattr(context, 'metadata', {}).get('model_selected_tool')
        if (self.card_metrics and context.resolved_molecule and not result.warnings
                and result.outcome == RunOutcome.COMPLETED and not any(t.warnings for t in result.tool_results)):
            selected_tool = 'property_calculator'
        if (selected_tool and result.success and len(result.tool_results) == 1
                and (not view or selected_tool == 'drug_likeness_assessment'
                     and view.get('status') == 'completed' and not view.get('warnings'))):
            observation = result.tool_results[0]
            if observation.tool_name == selected_tool and observation.quality.get('evidence_id'):
                complete = True
                if self.descriptor_completion_position is not None and selected_tool == 'drug_likeness_assessment':
                    current = self.entry.get('property_evidence')
                    if current:
                        rows = self.repeated_batch['rows'] if self.repeated_batch else [current]
                        check = property_comparison.lipinski_report(rows, [self.descriptor_completion_position], current=current)
                        answer, complete = check['content'], check['status'] == 'completed'
                    else:
                        answer, complete = '本次未核对到该分子的规则输入，请重新选择结构。', False
                elif selected_tool == 'drug_likeness_assessment':
                    from .goal_tools import molecular_facts
                    _, answer = molecular_facts(selected_tool, observation.data, rule_fields=self.rule_fields)
                else:
                    from .decision_chat import scientific_display_answer
                    from .scientific_obligations import requested_descriptor_metrics
                    metrics = (self.card_metrics or context.metadata.get('model_selected_metrics')
                               or requested_descriptor_metrics(self.query))
                    answer = scientific_display_answer([observation], concise=True, metrics=metrics or None)
                    molar = bool(re.search(r'g\s*/\s*mol|每摩尔|摩尔质量', self.query, re.I))
                    if answer and molar:
                        answer = answer.replace('分子量 (Da)', '摩尔质量 (g/mol)')
                    if answer and self.compare_fields:
                        comparison, complete = property_comparison.compare_descriptor_rows(
                            observation.data, self.compare_fields, molar=molar)
                        answer = '\n\n'.join([answer, comparison])
                    if answer and self.display_extrema and len(observation.data) > 1:
                        conclusions, complete, position = property_comparison.descriptor_extrema(
                            observation.data, self.display_extrema, molar=molar)
                        if position and self.entry.get('batch_property_evidence'):
                            from .displayed_science import remember_extreme
                            request, = self.display_extrema
                            operation = 'highest' if request['order'] == 'max' else 'lowest'
                            remember_extreme(self, self.entry, request['field'], operation, position,
                                             observation.data[position - 1]['smiles'])
                        answer = '\n\n'.join([answer, *conclusions])
                if answer:
                    view = dict(final_answer=answer, summary_answer=answer,
                                status='completed' if complete else 'partial', suppress_raw_answer=True)
                    if self.unresolved_display:
                        view.update(status='partial', success=False, partial=True,
                                    warnings=['已计算性质，未能确认附加要求是否需要进一步解释。'])
        if self.repeated_batch and result.outcome == RunOutcome.COMPLETED and 'property_evidence' in self.entry:
            current = self.entry['property_evidence']
            order = [row['smiles'] for row in self.repeated_batch['rows']]
            matches = property_comparison.descriptor_matches(current['canonical_smiles'], order)
            if len(matches) == 1:
                # Keep each physical receipt separate from the original published view.
                completed = dict(self.repeated_batch.get('completed_rows', {}))
                completed[str(matches[0])] = current
                self.entry['batch_property_evidence'] = dict(
                    self.repeated_batch, superseded_by_single=True, completed_rows=completed)
                metrics = current.get('requested_metrics', [])
                if self.descriptor_completion_position is not None:
                    metrics = context.metadata.get('metrics', ())
                if len(metrics) == 1:
                    self.entry['descriptor_metric'] = 'molecular_weight' if metrics[0] == 'mw' else metrics[0]
        if (self.chat_route == 'acknowledge' and result.outcome == RunOutcome.COMPLETED and not result.tool_results
                and context is not None and context.resolved_molecule is None
                and not result.metadata.get('waiting_for_input')):
            self._retain_acknowledged_results()
            return view
        if (re.search(r'pH', self.query, re.I) and re.search(r'pKa', self.query, re.I)
                and result.outcome == RunOutcome.COMPLETED and not result.tool_results
                and isinstance(result.final_answer, str)):
            answer = re.sub(
                r'pH\s*远离\s*pKa\s*时[，,]\s*离子态占主导(?:[，,]\s*而不是中性态)?',
                '仅凭 pH 远离 pKa 不能判断哪种形态占主导，需要区分酸和碱及 pH 的方向',
                result.final_answer, flags=re.I)
            if answer != result.final_answer:
                view = {'final_answer': answer, 'summary_answer': answer,
                        'suppress_raw_answer': True, 'status': 'completed', 'warnings': []}
        from src.agent.contracts.concept_request import masked_planning_query
        if (masked_planning_query(self.query)
                and result.outcome == RunOutcome.COMPLETED and not result.tool_results
                and isinstance(result.final_answer, str)):
            answer = result.final_answer
            same_substrate = re.compile(
                r'[^。.!！?？\n]*同一浓度[^。.!！?？\n]*同一(?:底物|配体)'
                r'[^。.!！?？\n]*可比[^。.!！?？\n]*')
            def correct_assay_conditions(match):
                if re.search(r'不能|无法|不足以|不保证', match.group()):
                    return match.group()
                return ('比较目标与脱靶实验时，应核对实验机制、底物和测定条件的可比性；'
                        '对于酶实验，还需分别核对底物浓度与各酶 Km 的关系，相同浓度本身不能保证结果可比')
            answer = same_substrate.sub(correct_assay_conditions, answer)
            same_conditions = re.compile(
                r'[^。.!！?？\n]*同一条件下(?:测定|测量)[^。.!！?？\n]*(?:目标|靶点)'
                r'[^。.!！?？\n]*(?:脱靶|反靶|对照)[^。.!！?？\n]*')
            answer = same_conditions.sub(
                '分别在经过验证且可比较的条件下测定目标与脱靶活性，报告各自条件后再比较选择性', answer)
            method_claim = re.compile(
                r'[^。.!！?？；;\n]*(?:SPR|ITC)[^。.!！?？；;\n]{0,100}'
                r'(?:确定|确认|解析|定位)[^。.!！?？；;\n]{0,30}(?:结合位点|结合模式)'
                r'(?:与结合模式)?', re.I)
            def correct_method(match):
                if re.search(r'不能|无法|不可|不足以|不应|不直接', match.group()):
                    return match.group()
                return ('可结合共晶结构、NMR 或定点突变等研究结合位点；'
                        'SPR 和 ITC 可支持结合及亲和力评估，但常规测量不能单独确定结合位点或结合模式')
            answer = method_claim.sub(correct_method, answer)
            answer = re.sub(
                r'(?:SPR\s*(?:/|和|与|及|、)\s*ITC|ITC\s*(?:/|和|与|及|、)\s*SPR)\s*'
                r'(?:等)?(?:测|测定|测量|确认|验证|评估)\s*(?:结合)?'
                r'(?:亲和力|动力学)\s*(?:和|与|及|/|、)\s*(?:结合)?(?:亲和力|动力学)'
                r'(?:\s*[（(]\s*k\s*[_-]?on\s*(?:/|和|与|及|、)\s*k\s*[_-]?off\s*[）)])?',
                'SPR 可在适当条件下估算结合动力学，常规 ITC 主要测定亲和力和热力学',
                answer, flags=re.I)
            docking_claim = re.compile(
                r'[^。.!！?？；;\n]*对接\s*[,，]?\s*(?:直接)?(?:确定|确认|证明)'
                r'[^。.!！?？；;\n]{0,30}(?:结合模式|结合姿势|结合位点)')
            def correct_docking_claim(match):
                if re.search(r'不能|无法|不可|不足以|不应|不直接', match.group()):
                    return match.group()
                return ('可利用共晶结构或 NMR 等实验研究结合模式；'
                        '分子对接只能提出待实验验证的结合姿势假设')
            answer = docking_claim.sub(correct_docking_claim, answer)
            docking_interpretation = re.compile(
                r'[^。.!！?？\n]*对接[^。.!！?？\n]*(?:了解|找出|识别|判断)'
                r'[^。.!！?？\n]*[。.!！?？]')
            def qualify_docking_interpretation(match):
                sentence = match.group()
                if re.search(r'假设|预测|待.*验证|实验验证|不能|无法', sentence):
                    return sentence
                return (sentence.replace('共晶/分子对接', '共晶或分子对接')
                        + '对接产生的姿势和相互作用是待实验验证的假设，不能单独确定结合模式或关键残基。')
            answer = docking_interpretation.sub(qualify_docking_interpretation, answer)
            intro_only = bool(re.search(
                r'以下(?:信息|内容|方面)[，,]\s*再(?:谈|讨论|说明|设计)(?:后续)?(?:实验|方案|实验设计)[。.!！]?\s*$',
                answer))
            if intro_only:
                answer += '\n\n本次未列出所需信息和实验步骤，请继续要求补充。'
            answer = '本次为通用实验规划，未分析所提供的结构；名称和具体药理信息尚未核验。\n\n' + answer
            view = {'final_answer': answer, 'summary_answer': answer,
                    'suppress_raw_answer': True, 'status': 'partial' if intro_only else 'completed', 'warnings': []}
        from src.agent.tools.target_observation import target_resolution_limit
        if (any(item.tool_name == 'target_database_search' and item.success
                and item.quality.get('validated') is True for item in result.tool_results)
                and target_resolution_limit(self.query) is not None):
            view = view or {'warnings': []}
            view.update(status='partial', success=False, partial=True)
        if self.consultation_topic == 'descriptor_concept':
            from .compound_descriptor_goal import interpret_descriptors
            view = interpret_descriptors(result, view, self.descriptor_interpretations, self.concept_question,
                                         self.descriptor_focus, self.descriptor_fields, metrics=self.card_metrics)
        if ('readiness' in target_fields
                and result.metadata.get('binding_profile') == 'medchat-web-v1'
                and result.outcome in {RunOutcome.COMPLETED, RunOutcome.PARTIAL}
                and any(item.tool_name == 'target_database_search' and item.success
                        and item.quality.get('validated') is True for item in result.tool_results)):
            view = view or {'warnings': []}
            view.setdefault('warnings', []).append(
                '结构记录未核验受体准备状态；需检查结构完整性、配体和口袋，并完成受体准备后才能判断。')
            view.update(status='partial', success=False, partial=True)
        if ((getattr(context, 'metadata', {}).get('scientific_plan_status') == 'ready'
             or result.metadata.get('binding_profile') == 'medchat-web-v1')
                and result.outcome in {RunOutcome.COMPLETED, RunOutcome.PARTIAL}
                and any(item.tool_name in {'property_calculator', 'admet_predictor'} and item.success
                        and item.quality.get('validated') is True for item in result.tool_results)
                and (self.resumed_named_admet is not None or _has_unverified_molecule_name(
                    context.query if self.contextual_property else self.query, result.tool_results))):
            view = view or {'status': result.outcome.value, 'warnings': []}
            if UNVERIFIED_NAME_WARNING not in view.get('warnings', []):
                view.setdefault('warnings', []).append(UNVERIFIED_NAME_WARNING)
        if (result.metadata.get('binding_profile') == 'medchat-web-v1'
                and result.success and result.outcome == RunOutcome.COMPLETED
                and not result.tool_results and not result.metadata.get('waiting_for_input')):
            # Carry the accepted record, never the model's interpretation.
            if getattr(context, 'metadata', {}).get('prior_target_context') is not None:
                self._retain_target_lookup()
            for context_key, evidence_key in (
                    ('prior_activity_context', 'activity_evidence'),
                    ('prior_candidate_context', 'candidate_evidence')):
                record = getattr(context, 'metadata', {}).get(context_key)
                if record is not None:
                    if record.get('scope') == 'generated_candidate':
                        self.entry['generated_candidate_evidence'] = deepcopy(self.history[-1]['generated_candidate_evidence'])
                    elif context_key == 'prior_candidate_context' and record.get('scope') in {
                            'selected_descriptor', 'last_descriptor_observations'}:
                        self.entry['descriptor_carry'] = property_comparison.descriptor_context(self.history, self.session_id)
                    else:
                        self.entry[evidence_key] = deepcopy(self.history[-1][evidence_key])
            if getattr(context, 'metadata', {}).get('prior_activity_context') is not None:
                self._retain_activity_selection()
                answer = (view or {}).get('final_answer', result.final_answer)
                displayed = activity_explanation_text(answer, self.query)
                if displayed != answer:
                    view = view or {'status': 'completed', 'warnings': []}
                    view.update(final_answer=displayed, summary_answer=displayed,
                                suppress_raw_answer=True)
            candidate_context = getattr(context, 'metadata', {}).get('prior_candidate_context')
            if candidate_context and candidate_context.get('candidates'):
                answer = (view or {}).get('final_answer', result.final_answer)
                displayed = answer
                if candidate_context.get('admet_reads') and answer.lstrip().startswith('{'):
                    from src.agent.contracts.decision import DecisionProtocolError, decode_protocol_json
                    from src.agent.admet_readback import valid_admet_read
                    try:
                        read = decode_protocol_json(answer, max_bytes=4096, max_depth=3)
                    except DecisionProtocolError:
                        read = None
                    if isinstance(read, dict) and read.get('source') == 'admet':
                        if valid_admet_read(read) and not read['remaining']:
                            reply = self.admet_read_result(read)
                        else:
                            reply = {'content': '请确认要读取的候选和端点。', 'status': 'partial'}
                        return {'final_answer': reply['content'], 'summary_answer': reply['content'],
                                'status': reply['status'], 'partial': reply['status'] != 'completed',
                                'success': reply['status'] == 'completed', 'suppress_raw_answer': True}
                if not re.search(
                        r'完整(?:精度|原值|数值)|原始(?:精度|数值)|(?:不要|不|无需)(?:四舍五入|舍入)|'
                        r'保留(?:所有|全部)小数|(?:保留|精确到)\s*[一二三四五六七八九十\d]+位|'
                        r'\b(?:full|original)\s+precision\b|\bunrounded\b', self.query, re.I):
                    from .decision_chat import _display_prediction_value
                    numbers = {rendered: _display_prediction_value(endpoint['value'])
                        for row in candidate_context['candidates']
                        for endpoint in row.get('admet', {}).get('endpoints', {}).values()
                        for rendered in (str(endpoint['value']), *(format(endpoint['value'], f'.{digits}g')
                            for digits in range(5, 17)))}
                    numbers = {raw: shown for raw, shown in numbers.items() if raw != shown}
                    if numbers:
                        # Match accepted values and their directly rounded
                        # representations; leave unrelated numbers untouched.
                        displayed = re.sub(
                            r'(?<![A-Za-z0-9_./+\-])(?:' + '|'.join(map(re.escape, numbers))
                            + r')(?![A-Za-z0-9_]|\.\d)', lambda match: numbers[match[0]], displayed)
                if 'solubility_aqsoldb' not in self.query.casefold():
                    displayed = re.sub(r'(?<![A-Za-z0-9_])Solubility_AqSolDB(?![A-Za-z0-9_])',
                                       '水溶解度', displayed, flags=re.I)
                    displayed = re.sub(r'(水溶解度\s*[（(])\s*水溶解度\s*[，,]\s*',
                                       r'\1', displayed)
                if 'prior_candidate_context' not in self.query.casefold():
                    displayed = re.sub(r'候选分子上下文\s*[（(]\s*`?prior_candidate_context`?\s*[）)]'
                                       r'(?:里|中)记录的', '本会话已记录的', displayed, flags=re.I)
                    displayed = re.sub(r'(?<![A-Za-z0-9_])prior_candidate_context(?![A-Za-z0-9_])',
                                       '已有计算与预测记录', displayed, flags=re.I)
                displayed = re.sub(r'^这是聊天请求[，,]\s*', '', displayed)
                if displayed != answer:
                    view = view or {'status': 'completed', 'warnings': []}
                    view.update(final_answer=displayed, summary_answer=displayed,
                                suppress_raw_answer=True)
        if self.mixed_history_view is None or result.outcome == RunOutcome.CANCELLED:
            return view
        prior = self.mixed_history_view
        if result.outcome not in {RunOutcome.COMPLETED, RunOutcome.PARTIAL}:
            return {'final_answer': prior['content'], 'summary_answer': prior['content'],
                    'mixed_history_failure': True, 'status': result.outcome.value, 'warnings': []}
        view = view or {'status': result.outcome.value, 'warnings': []}
        if result.tool_results:
            if (not view.get('summary_answer') and result.metadata.get('scientific_plan_status') == 'ready'
                    and all(item.tool_name == 'property_calculator' and item.success
                            and item.quality.get('validated') is True for item in result.tool_results)):
                from .decision_chat import scientific_display_answer
                answer = scientific_display_answer(result.tool_results, concise=True,
                                                   metrics=result.metadata.get('metrics'))
                if answer:
                    view.update(final_answer=answer, summary_answer=answer)
            view['prefix'] = '\n\n'.join(filter(None, (prior['content'], view.get('prefix'))))
        else:
            content = prior['content'] + '\n\n' + (result.final_answer or result.message)
            view.update(final_answer=content, summary_answer=content)
        if prior['status'] != 'completed':
            view['status'] = 'partial'
        return view

    def _capture(self, result, *, context, target_fields, reverse_count=10, reverse_restricted=False):
        """Read only accepted Pi observations; never turn model prose into state."""
        if (result.metadata.get('binding_profile') != 'medchat-web-v1'
                or result.metadata.get('waiting_for_input')
                or not isinstance(result.outcome, RunOutcome)
                or result.outcome == RunOutcome.CANCELLED
                or (self.concept_history is None
                    and result.outcome not in {RunOutcome.COMPLETED, RunOutcome.PARTIAL})):
            return None
        if self.concept_history is not None:
            if context.query != self.concept_history[0]:
                return None
            view = self.concept_history[1]
            # Even with no historical question in the model input, never show
            # a model-authored claim about a user's earlier values as evidence.
            if result.tool_results or result.outcome != RunOutcome.COMPLETED or not result.success:
                # A zero-step concept plan must not normally produce an
                # observation. Retain history rather than silently dropping it.
                concept = '概念解释本轮未能安全完成，请分开请求后重试。'
            else:
                concept = result.final_answer
            if _MODEL_HISTORY_CLAIM.search(concept):
                concept = '概念解释暂不可用；模型回答包含未经验证的历史结果表述。'
            self.safe_concept_history = concept + '\n历史数值仅保留于科学记录。'
            answer = view['content'] + '\n\n概念解释\n\n' + concept
            summary = view.get('summary_content', view['content']) + '\n\n概念解释\n\n' + concept
            return {'final_answer': answer, 'summary_answer': summary,
                    'suppress_raw_answer': True,
                    'mixed_history_failure': result.outcome not in {RunOutcome.COMPLETED, RunOutcome.PARTIAL},
                    'status': (result.outcome.value if result.outcome not in {RunOutcome.COMPLETED, RunOutcome.PARTIAL}
                               else 'completed' if (view['status'] == 'completed'
                                                     and concept == result.final_answer) else 'partial'),
                    'warnings': []}
        raw = {**result.to_legacy_dict(), 'trace_id': result.trace_id}
        if not raw['tool_result_sequence']:
            return None
        from src.agent.scientific_session.web_requirements import reviewed_prediction_text
        query = reviewed_prediction_text(context)
        reviewed = getattr(context, 'metadata', {}).get('reviewed_comparison')
        report = reviewed or getattr(context, 'metadata', {}).get('reviewed_evaluation', {})
        if context.resolved_molecule is not None:
            if getattr(context, 'metadata', {}).get('reviewed_card_speaker') is True:
                from src.agent.scientific_session.web_requirements import card_speaker_text
                query = card_speaker_text(query) or query
            query = context.resolved_molecule.routing_query(query)
        elif report:
            from src.agent.planning.evaluation_request import reviewed_report_text
            # The journal keeps the original question and the observed target.
            query = reviewed_report_text(query, report, report['tools'])
        # Candidate/property evidence is independently projected from accepted
        # structured observations. Target-design answers are often rendered as
        # Markdown/scientific reports rather than the legacy JSON audit text;
        # requiring that text to be JSON would silently lose reusable evidence.
        from src.agent.candidate_evidence_followup import accepted_candidate_evidence, accepted_generated_candidate_evidence
        candidate_sequence = [item for item in raw['tool_result_sequence']
            if isinstance(item, dict) and item.get('status') == 'succeeded'
            and item.get('success') is True and item.get('error') is None
            and isinstance(item.get('quality'), dict)
            and item['quality'].get('validated') is True
            and item['quality'].get('scientific_usable') is not False]
        # Ranking reuse is authorized by the server-owned checkpoint and the
        # current reverse-source receipt, not by model prose. Keep this
        # separately from the cited closure used by generic follow-ups: a
        # model may omit an evidence_id even though the reverse observation
        # itself is complete and independently revalidated by the boundary.
        reverse_sequence = [item for item in candidate_sequence
            if item.get('tool_name') == 'reverse_target_predictor']
        candidate_snapshot = {**raw, 'tool_result_sequence': candidate_sequence}
        generated_evidence = accepted_generated_candidate_evidence(raw, query, self.session_id)
        if generated_evidence is not None:
            self.entry['generated_candidate_evidence'] = generated_evidence
        from src.agent.target_structure_followup import accepted_target_evidence, accepted_target_function_evidence
        target_evidence = accepted_target_evidence(candidate_snapshot, self.session_id)
        if target_evidence is not None:
            self.entry['target_structure_evidence'] = target_evidence
        if (len(result.tool_results) == 1 and result.tool_results[0].tool_name == 'target_database_search'
                and result.tool_results[0].quality.get('accession_functions')):
            from src.agent.target_structure_followup import displayed_target_batch
            from src.agent.tools.target_observation import target_resolution_limit
            from .decision_chat import _target_display_answer, web_display_observations
            blocks = web_display_observations(result, concise=True)
            if (not blocks or len(blocks) != 1 or not blocks[0].get('accession_functions')
                    or blocks[0]['evidence_id'] != result.tool_results[0].quality.get('evidence_id')):
                return None
            block = blocks[0]
            experimental = 'experimental' in target_fields
            answer = _target_display_answer(block['data'], concise=True, experimental_only=experimental,
                resolution_limit=target_resolution_limit(query), accession_functions=block['accession_functions'])
            if answer:
                if len(block['accession_functions']) > 1:
                    self.entry['target_batch_evidence'] = displayed_target_batch(block, self.session_id)
                if target_evidence is not None:
                    target_evidence['evidence_id'] = block['evidence_id']
                incomplete = result.outcome != RunOutcome.COMPLETED or (experimental and any(
                    not any(structure.get('structure_type') == 'experimental'
                            for structure in row.get('recommended_structures', []))
                    for row in result.tool_results[0].data or []))
                return {'final_answer': answer, 'summary_answer': answer,
                        'status': 'partial' if incomplete else 'completed',
                        'partial': incomplete, 'success': not incomplete}
        target_function = accepted_target_function_evidence(candidate_snapshot, self.session_id)
        if target_function is not None:
            self.entry['target_function_evidence'] = target_function
        candidate_evidence = accepted_candidate_evidence(candidate_snapshot, query, self.session_id)
        logger.info("candidate evidence capture observations=%d accepted=%d candidates=%d",
                    len(raw['tool_result_sequence']), len(candidate_sequence),
                    len(candidate_evidence.get('candidates', [])) if candidate_evidence else 0)
        if candidate_evidence is not None:
            from .property_constraints import generation_scope_matches
            if generation_scope_matches(candidate_snapshot, candidate_evidence):
                candidate_evidence['generation_scope_verified'] = True
                activity = evidence_followup.accepted_generated_activity_evidence(
                    raw, candidate_evidence, query, self.session_id)
                if activity is not None:
                    candidate_evidence['generated_activity_evidence'] = activity
            self._store_candidate_evidence(candidate_evidence)
        if target_fields and {item['tool_name'] for item in candidate_sequence} == {'target_database_search'}:
            from .decision_chat import web_scientific_display
            experimental = 'experimental' in target_fields
            function = 'function' in target_fields
            annotated = bool(target_function and target_function.get('function'))
            answer = web_scientific_display(result, concise=True, experimental_only=experimental,
                                            include_target_function=function and annotated)
            if answer:
                missing = result.outcome != RunOutcome.COMPLETED or not result.success
                if function and not annotated:
                    from src.agent.target_structure_followup import target_function_summary
                    answer += '\n\n' + (target_function_summary(target_function)['content'] if target_function
                                         else '本次未取得可核对的单一靶点功能注释。')
                    missing = True
                if experimental:
                    missing |= any(not any(isinstance(structure, dict)
                                           and structure.get('structure_type') == 'experimental'
                                           for structure in row.get('recommended_structures', []))
                                   for item in candidate_sequence for row in item.get('data') or []
                                   if isinstance(row, dict))
                if 'preparation' in target_fields:
                    answer += ('\n\n受体选择与准备需核查蛋白链、目标构象和突变状态、'
                               '缺失残基及结构完整性、共晶配体和对接口袋，以及水分子与辅因子。'
                               '准备时需按具体体系处理质子化状态并检查结构；'
                               '可用共晶配体重对接评估流程。本次未准备受体，也未执行对接。')
                return {'final_answer': answer, 'summary_answer': answer,
                        'status': 'partial' if missing else 'completed',
                        'warnings': ['靶点功能注释未返回。'] if function and not annotated else [],
                        'partial': missing, 'success': not missing}
        if (getattr(context, 'metadata', {}).get('scientific_plan_status') == 'ready'
                and context.workflow_name in {'web-property-v1', 'web-property-batch-v1', 'web-admet-v1', 'web-admet-batch-v1', 'web-property-admet-batch-v1'}
                and result.metadata.get('workflow_version') == context.workflow_name):
            # Reviewed compiler workflows do not produce a model-cited JSON
            # answer. Reuse their validated observations through the same
            # molecular identity/provenance gate as the ordinary Pi path.
            properties = property_comparison.accepted_property_evidence(raw, query, self.session_id)
            if (properties is None and context.metadata.get('model_selected_tool')
                    and (self.repeated_batch or self.descriptor_repeat_of or self.descriptor_completion_position is not None)):
                # A selection may identify the row without spelling its SMILES in the request.
                # Check the actual observation against the server-bound plan before saving its focus.
                bound = context.metadata['scientific_plan']['smiles']
                if bound:
                    properties = property_comparison.accepted_property_evidence(raw, bound, self.session_id)
            self.entry['agent_used'] = True
            if properties is not None:
                self.entry.pop('descriptor_carry', None)
                metrics = context.metadata.get('metrics', ())
                if (context.metadata.get('required_tools') == ['property_calculator']
                        and metrics and set(metrics) <= {'mw', 'logp'}):
                    properties['requested_metrics'] = list(metrics)
                self.entry['property_evidence'] = properties
            batch_properties = property_comparison.accepted_batch_property_evidence(raw, query, self.session_id)
            if batch_properties is not None:
                self.entry['batch_property_evidence'] = batch_properties
                metrics = context.metadata.get('metrics', ())
                if len(metrics) == 1 and metrics[0] in {'mw', 'logp'}:
                    self.entry['descriptor_metric'] = {'mw': 'molecular_weight', 'logp': 'logp'}[metrics[0]]
            if (context.workflow_name == 'web-property-batch-v1' and result.success
                    and 'drug_likeness_assessment' in {item['tool_name'] for item in raw['tool_result_sequence']}):
                from .decision_chat import web_scientific_display
                answer = web_scientific_display(result, concise=True)
                if answer:
                    return {'final_answer': answer, 'summary_answer': answer, 'status': 'completed'}
            if {item['tool_name'] for item in raw['tool_result_sequence']} == {'property_calculator'}:
                # A split explanation can mention fields excluded from the
                # calculation. Keep the reviewed projection for that report.
                split = self.consultation_topic == 'descriptor_concept' and context.metadata.get('model_selected_metrics')
                view = (None if split or context.workflow_name == 'web-property-batch-v1' else
                        property_comparison.descriptor_result(
                            self.query, properties, self.history, self.session_id))
                if self.comparison_metrics and result.success:
                    from .decision_chat import scientific_display_answer
                    answer = scientific_display_answer(result.tool_results, concise=True,
                                                       metrics=result.metadata.get('metrics'))
                    rows = [row for item in result.tool_results if item.tool_name == 'property_calculator'
                            for row in (item.data or ()) if isinstance(row, dict)]
                    comparison, complete = property_comparison.compare_descriptor_rows(
                        rows, self.comparison_metrics, subtract=self.subtraction, order=self.comparison_order)
                    if answer:
                        view = {'final_answer': answer + ('\n\n' + comparison if comparison else ''),
                                'summary_answer': answer + ('\n\n' + comparison if comparison else ''),
                                'status': 'completed' if complete else 'partial',
                                'warnings': [] if complete else ['未能完成全部结果比较。']}
                if properties is not None and result.success:
                    from rdkit import Chem
                    molecule = Chem.MolFromSmiles(properties['canonical_smiles'])
                    if molecule is not None and len(Chem.GetMolFrags(molecule)) > 1:
                        from .decision_chat import scientific_display_answer
                        answer = scientific_display_answer(result.tool_results, concise=True,
                                                           metrics=result.metadata.get('metrics'))
                        if answer:
                            if view is None:
                                view = {'final_answer': answer, 'summary_answer': answer,
                                        'status': result.outcome.value, 'warnings': []}
                            note = ('这些数值基于输入的完整多组分结构，包含所有片段；未自动去盐或中和。'
                                    '计算 logP 不能直接当作游离碱的实验分配系数。')
                            for field in ('final_answer', 'summary_answer'):
                                view[field] += '\n\n' + note
                from .property_constraints import _accepted, property_constraint_report
                accepted = [item for item in candidate_sequence if _accepted(item, 'property_calculator')]
                rows = accepted[0]['data'] if len(accepted) == 1 and isinstance(accepted[0].get('data'), list) else []
                report = property_constraint_report(self.descriptor_work or self.query, rows)
                if report:
                    from .decision_chat import scientific_display_answer
                    if view is None:
                        answer = scientific_display_answer(result.tool_results, concise=True,
                                                           metrics=result.metadata.get('metrics')) or ''
                        view = {'final_answer': answer, 'summary_answer': answer,
                                'status': result.outcome.value, 'warnings': []}
                    for field in ('final_answer', 'summary_answer'):
                        view[field] += '\n\n' + report[0]
                    if report[1]:
                        view['warnings'].append('部分约束未验证。')
                        view.update(status='partial', success=False, partial=True)
                return view
            from src.agent.planning.request_parsing import positive_intent_text
            from .decision_chat import _requested_admet_endpoints, web_scientific_display
            requested_endpoints = self.report_admet_endpoints
            if requested_endpoints is None:
                requested_endpoints = self.batch_admet_endpoints or _requested_admet_endpoints(
                    self.resumed_named_admet or self.query)
            solubility_requested_smiles = None
            if 'Solubility_AqSolDB' in requested_endpoints:
                plan = result.metadata.get('scientific_plan', {})
                requested_smiles = (plan.get('canonical_smiles') or '').splitlines()
                if plan.get('status') == 'ready' and len(requested_smiles) >= 2:
                    solubility_requested_smiles = requested_smiles
            bound_report = None
            if (context.workflow_name in {'web-admet-v1', 'web-property-admet-batch-v1'}
                    and 'property_calculator' in result.metadata.get('required_tools', [])):
                from .property_constraints import _accepted, property_constraint_report
                property_items = [item for item in candidate_sequence if _accepted(item, 'property_calculator')]
                property_rows = (property_items[0]['data'] if len(property_items) == 1
                                 and isinstance(property_items[0].get('data'), list) else [])
                bound_report = property_constraint_report(self.query, property_rows)
            if ('admet_predictor' in {item['tool_name'] for item in raw['tool_result_sequence']}
                    and (requested_endpoints or self.admet_report or bound_report)):
                answer = web_scientific_display(result, concise=True,
                                                requested_admet_endpoints=requested_endpoints,
                                                focused_admet_only=(bool(self.batch_admet_endpoints or self.report_admet_endpoints)
                                                    or solubility_requested_smiles is not None
                                                    or bool(re.search(r'只(?:看|比较|对比|显示|列出|关注|给出)',
                                                                      positive_intent_text(self.query)))))
                if answer:
                    from .property_constraints import _accepted
                    observations = [item for item in candidate_sequence if _accepted(item, 'admet_predictor')]
                    rows = [row for item in observations for row in item.get('data', []) if isinstance(row, dict)]
                    missing = [name for name in requested_endpoints if not rows or any(
                        not any(key.casefold() == name.casefold() and isinstance(endpoint, dict)
                                and endpoint.get('source') == 'admet_ai_model'
                                and endpoint.get('validity') != 'out_of_range'
                                for key, endpoint in row.get('admet', {}).get('endpoints', {}).items())
                        for row in rows)]
                    warnings = []
                    if (self.report_admet_endpoints or (self.batch_admet_endpoints or len(requested_endpoints) > 1)
                            and not missing) and candidate_evidence:
                        # A follow-up ordinal refers to this endpoint table, not to a generated card.
                        candidate_evidence['read_focus'] = dict(
                            positions=list(range(1, len(rows) + 1)), endpoints=list(requested_endpoints))
                    if missing:
                        mixed_batch = any(item.tool_name == 'admet_predictor' and item.status.value == 'partial'
                                          for item in result.tool_results)
                        label = '整批分子未能全部获得请求端点：' if mixed_batch else '模型未返回或无法使用请求端点：'
                        answer += '\n\n' + label + '、'.join(missing) + '。'
                        warnings.append('部分请求端点未返回。')
                    if solubility_requested_smiles is not None:
                        from src.agent.admet_readback import solubility_prediction_comparison
                        comparison = solubility_prediction_comparison(
                            candidate_evidence, self.session_id, solubility_requested_smiles)
                        if comparison:
                            answer += '\n\n' + comparison['content']
                            if comparison['status'] == 'partial':
                                warnings.append('最高预测值相同，无法确定唯一领先者。')
                            elif self.batch_admet_endpoints == ('Solubility_AqSolDB',) and not missing:
                                candidate_evidence['read_focus']['leading_positions'] = comparison['leading_positions']
                        else:
                            answer += '\n\n缺少整批可核对的水溶解度预测，无法比较。'
                            warnings.append('水溶解度预测比较未完成。')
                    if self.admet_report:
                        from .goal_admet import report_notes
                        notes, pending = report_notes(self.admet_report, requested_endpoints, rows)
                        answer = '\n\n'.join([answer, *notes])
                        warnings.extend(pending)
                    if bound_report:
                        answer += '\n\n' + bound_report[0]
                        if bound_report[1]:
                            warnings.append('部分约束未验证。')
                    incomplete = bool(warnings)
                    return {'final_answer': answer, 'summary_answer': answer,
                            'status': 'partial' if incomplete else result.outcome.value,
                            'success': result.success and not incomplete,
                            'partial': result.partial or incomplete, 'warnings': warnings}
            return None
        try:
            audit = json.loads(result.final_answer)
            cited = {block['evidence_id'] for block in audit['observations'] if 'data' in block}
        except (ValueError, TypeError, KeyError):
            return None
        # Uncited/failed results remain in the immutable audit and partial
        # diagnostics, but cannot authorize a later scientific follow-up.
        eligible = {**raw, 'tool_result_sequence': [item for item in raw['tool_result_sequence']
            if item.get('quality', {}).get('evidence_id') in cited]}
        self.entry['agent_used'] = True
        properties = property_comparison.accepted_property_evidence(eligible, query, self.session_id)
        batch = property_comparison.accepted_batch_property_evidence(eligible, query, self.session_id)
        if batch is not None:
            self.entry['batch_property_evidence'] = batch
        if properties is not None:
            if (context.resolved_molecule is not None and len(raw['tool_result_sequence']) == 1
                    and raw['tool_result_sequence'][0]['tool_name'] == 'property_calculator'):
                from .scientific_obligations import requested_descriptor_metrics
                from src.agent.planning.request_parsing import positive_intent_text
                metrics = self.card_metrics or requested_descriptor_metrics(positive_intent_text(context.query))
                if metrics and set(metrics) <= {'mw', 'logp'}:
                    properties['requested_metrics'] = list(metrics)
            self.entry['property_evidence'] = properties
        prediction_input = None
        meta = getattr(context, 'metadata', {})
        if 'row_authority' in meta and meta.get('selected_prediction', {}).get('tool') == 'activity_predictor':
            from src.agent.scientific_session.web_bindings import row_activity_input
            prediction_input = row_activity_input(context)
        activity = evidence_followup.accepted_activity_evidence(
            eligible, query, self.session_id, prediction_input=prediction_input)
        if activity is not None:
            self.entry['activity_evidence'] = activity
        from src.agent.candidate_evidence_followup import accepted_candidate_evidence
        candidate_evidence = accepted_candidate_evidence(eligible, query, self.session_id)
        if candidate_evidence is not None:
            from .property_constraints import generation_scope_matches
            if generation_scope_matches(eligible, candidate_evidence):
                candidate_evidence['generation_scope_verified'] = True
                generated_activity = evidence_followup.accepted_generated_activity_evidence(
                    eligible, candidate_evidence, query, self.session_id)
                if generated_activity is not None:
                    candidate_evidence['generated_activity_evidence'] = generated_activity
            self._store_candidate_evidence(candidate_evidence)
        if self.reverse_boundary is not None:
            reverse_snapshot = {**raw, 'tool_result_sequence': reverse_sequence}
            pointer = self.reverse_boundary.capture(reverse_snapshot, session_id=self.session_id)
            if pointer is not None:
                self.entry['reverse_target_evidence'] = pointer
        view = None
        # A scoped prediction binds exactly one operand and tool. A comparison
        # mentioned in a hold cannot create another result or change this one.
        if 'row_authority' not in meta and (
                not reviewed or len(reviewed['tools']) > 1 or reviewed['order'] != 'input' or 'filter' in reviewed):
            view = evidence_followup.comparison_answer(query if reviewed else self.query, eligible,
                                                       self.session_id, reviewed=reviewed)
        if view and activity and 'activity_display_order' in view:
            self.entry['activity_display_order'] = view.pop('activity_display_order')
            if reviewed and reviewed['order'] != 'input':
                self.entry['activity_ranking'] = reviewed['order']
            if reviewed and 'filter' in reviewed:
                self.entry['activity_filter'] = dict(reviewed['filter'])
        elif reviewed and activity:
            self.entry['activity_display_order'] = list(activity['smiles'])
        tools = {item['tool_name'] for item in raw['tool_result_sequence']}
        # A descriptor or rules step does not satisfy a missing prediction.
        focus = report.get('admet_endpoints', self.report_admet_endpoints)
        if (candidate_evidence is not None and 'admet_predictor' in tools
                and (focus is not None or tools.issubset(PROFILE_TOOLS))):
            from .decision_chat import _requested_admet_endpoints, web_scientific_display
            requested = focus
            if requested is None:
                requested = _requested_admet_endpoints(self.resumed_named_admet or self.query)
            if requested:
                from src.agent.planning.request_parsing import positive_intent_text
                answer = web_scientific_display(result, concise=True, requested_admet_endpoints=requested,
                    focused_admet_only=bool(focus or re.search(
                        r'只(?:看|比较|对比|显示|列出|关注|给出)', positive_intent_text(self.query))))
                if answer:
                    rows = candidate_evidence['candidates']
                    if focus:
                        candidate_evidence['read_focus'] = dict(
                            positions=list(range(1, len(rows) + 1)), endpoints=list(requested))
                    missing = [name for name in requested if any(
                        name.casefold() not in {key.casefold() for key in row.get('admet', {}).get('endpoints', {})}
                        for row in rows)]
                    if missing:
                        answer += '\n\n模型未返回或无法使用请求端点：' + '、'.join(missing) + '。'
                    view = {'final_answer': answer, 'summary_answer': answer,
                            'status': 'partial' if missing else result.outcome.value,
                            'success': result.success and not missing,
                            'partial': result.partial or bool(missing),
                            'warnings': ['部分请求端点未返回。'] if missing else []}
        if activity is not None and self.activity_report:
            from .activity_quantity import activity_report_note
            view = view or {'status': raw['status'], 'warnings': []}
            note = activity_report_note(self.activity_report)
            view['prefix'] = '\n\n'.join(filter(None, (view.get('prefix'), note)))
            if 'applicability' in self.activity_report:
                view.update(status='partial', success=False, partial=True)
        if tools == {'property_calculator'} and not (
                self.consultation_topic == 'descriptor_concept' and self.card_metrics):
            view = property_comparison.descriptor_result(
                self.query, properties, self.history, self.session_id) or view
            from src.agent.planning.request_parsing import positive_intent_text
            if re.search(r'(?:哪个|哪一个|哪种)更(?:疏水|亲脂)', positive_intent_text(self.query)):
                from src.agent.candidate_evidence_followup import hydrophobic_comparison
                comparison = hydrophobic_comparison(candidate_evidence, self.session_id)
                view = view or {'status': raw['status'], 'warnings': []}
                notice = comparison or '缺少两者可核对的计算 logP，无法完成疏水性比较。'
                view['prefix'] = '\n\n'.join(filter(None, (view.get('prefix'), notice)))
                if comparison is None:
                    view.update(status='partial', success=False, partial=True)
        if tools == {'reverse_target_predictor'}:
            pointer = self.entry.get('reverse_target_evidence')
            content = (self.reverse_boundary.render_prefix(pointer, session_id=self.session_id,
                       count=reverse_count) if pointer is not None else None)
            if content is None:
                self.entry.pop('reverse_target_evidence', None)
                view = {'final_answer': '排名证据不可用：无法确认同会话、已接受且仍有效的来源；请重新运行反向寻靶。',
                        'status': 'partial', 'warnings': ['rank_source_unavailable']}
            elif reverse_restricted:
                notice = '当前不展示排名，请明确希望查看的排名范围。'
                view = {'final_answer': notice, 'summary_answer': notice + '完整排名包含在明细中。',
                        'summary_answer_without_details': notice,
                        'status': raw['status'], 'warnings': []}
            else:
                summary = self.reverse_boundary.render_prefix(pointer, session_id=self.session_id,
                    count=reverse_count, concise=True)
                if summary is None:
                    self.entry.pop('reverse_target_evidence', None)
                    view = {'final_answer': '排名证据不可用：无法确认同会话、已接受且仍有效的来源；请重新运行反向寻靶。',
                            'status': 'partial', 'warnings': ['rank_source_unavailable']}
                else:
                    view = {'final_answer': content, 'summary_answer': summary,
                            'summary_kind': 'reverse_target_rank_v1',
                            'status': raw['status'], 'warnings': []}
        constraints = generation_constraint_report(eligible, context.query)
        if constraints is not None:
            view = view or {'status': raw['status'], 'warnings': []}
            view['prefix'] = '\n\n'.join(filter(None, (view.get('prefix'), constraints)))
        return view
