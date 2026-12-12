import asyncio
import json
from types import SimpleNamespace

import pytest

from src.agent.contracts.decision import ClarifyDecision, FinishDecision, ToolDecision
from src.web import default_tool_selection as selection


def test_subjects_bind_only_whole_literal_or_verified_inputs():
    assert selection.selection_subjects("CCO 和 CCN，你会先看哪一个？") == {
        "smiles:1": "CCO", "smiles:2": "CCN"}
    assert selection.selection_subjects("麻烦看看 UniProt: P01308。") == {"uniprot:1": "P01308"}
    assert selection.selection_subjects("UniProt: P02768") == {"uniprot:1": "P02768"}
    assert selection.selection_subjects("How heavy is CCO?") == {"smiles:1": "CCO"}
    assert selection.selection_subjects("我指刚才那个。", referenced_smiles=("CCN",)) == {"smiles:1": "CCN"}
    assert selection.selection_subjects("这次说的是 CCO。", referenced_smiles=("CCN",)) == {"smiles:1": "CCO"}
    assert not selection.selection_subjects("SMILES: CCO invalid_suffix", referenced_smiles=("CCN",))
    assert not selection.selection_subjects("Vitamin C is often discussed.")
    assert selection.selection_subjects("SMILES: C") == {"smiles:1": "C"}
    assert selection.selection_subjects("CCO、CCN、C，谁更重？") == {
        "smiles:1": "CCO", "smiles:2": "CCN", "smiles:3": "C"}


def test_input_graph_context_cannot_import_an_external_or_ambiguous_identity():
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request
    assert selection.literal_structure_context('Vitamin C 为什么常作举例？') == []
    assert selection.literal_structure_context('解释一下 UniProt: P01308。') == []
    with pytest.raises(DecisionAdmissionError, match='subject_identifier_ambiguous'):
        selection.literal_structure_context('C1CCC1 是哪个蛋白？')
    with pytest.raises(DecisionAdmissionError, match='untrusted_request_field'):
        prepare_web_request({'message':'为什么使用 CCO？', 'input_structures':[{'smiles':'CCN'}]},
                            session_id='owner', trace_id='trace')


@pytest.mark.parametrize("query, expected", [
    ("CCO、C1CCC1，谁的块头更大？", {"smiles:1": "CCO", "smiles:2": "C1CCC1"}),
    ("SMILES: C1COC1，这个分子能不能过血脑屏障？", {"smiles:1": "C1COC1"}),
    ("分析 SMILES: C1CCC1，并查 UniProt: C1COC1 的功能。",
     {"smiles:1": "C1CCC1", "uniprot:1": "C1COC1"}),
    ("UniProt: C1CCC1 的功能是什么？", {"uniprot:1": "C1CCC1"}),
])
def test_cyclic_smiles_and_uniprot_keep_their_requested_roles(query, expected):
    assert selection.selection_subjects(query) == expected


def test_ambiguous_single_identifier_requires_its_role():
    from src.web.decision_request import DecisionAdmissionError

    with pytest.raises(DecisionAdmissionError, match="subject_identifier_ambiguous"):
        selection.selection_subjects("看看 C1CCC1。", referenced_smiles=("CCO",))


@pytest.mark.parametrize("query", ["不要计算 CCO，只解释概念。", "把 CCO 保存到库里。", "用 CCO 训练模型。",
                                    "把 CCO 与 6SAM 进行分子对接。", "CCO，请不要使用任何工具。",
                                    "先核对 CCO 的理化性质，接着训练并保存分类模型。"])
def test_reserved_actions_do_not_open_default_tool_selection(query):
    assert selection.selection_subjects(query) == {}


@pytest.mark.parametrize('query', ['为什么在课堂上用 CCO 来讲分子性质？',
                                   'CCO 的类药性是一条规则的名称吗？'])
def test_a_descriptor_topic_offers_a_model_proposal_without_admitting_a_scientific_workflow(query):
    from src.web.scientific_obligations import ScientificObligationCompiler
    from src.web.web_request import prepare_web_request
    assert not ScientificObligationCompiler.is_profile_candidate(query)
    prepared = prepare_web_request({'message': query, 'enable_rag': False}, session_id='owner', trace_id='new')
    assert prepared.request_kind == 'chat' and not prepared.allowed_tools
    assert selection.selection_subjects(query) == {'smiles:1': 'CCO'}


@pytest.mark.parametrize('query', [
    '请不要保存结果；我想知道 CCO 在脂质环境中亲不亲和。',
    '先不要计算 CCN 的分子量。仅检查 CCO 是否符合 Lipinski。',
])
def test_prohibited_operation_does_not_hide_an_independent_read_or_add_its_subject(query):
    assert selection.selection_subjects(query) == {'smiles:1': 'CCO'}


def test_compiled_likeness_check_does_not_receive_the_excluded_descriptor_subject():
    from src.web.web_request import prepare_web_request
    from src.agent.scientific_session.web_requirements import workflow_steps
    query = '先不要计算 CCN 的分子量。仅检查 CCO 是否符合 Lipinski。'
    prepared = prepare_web_request({'message': query, 'enable_rag': False}, session_id='owner', trace_id='new')
    assert prepared.context.query == query
    step, = workflow_steps(prepared.requirements)
    assert step.tool_name == 'drug_likeness_assessment' and 'CCN' not in str(step.input_data)


def test_selected_prediction_uses_the_affirmative_subject_and_keeps_the_original_controls():
    from src.web.web_request import prepare_web_request
    from src.agent.scientific_session.web_requirements import workflow_steps
    query = '先不要计算 CCN 的分子量。想了解 CCO 的血脑屏障通透性。'
    prepared = prepare_web_request({'message': query, 'enable_rag': False}, session_id='owner', trace_id='new',
                                   prediction_tool='admet_predictor', prediction_smiles=['CCO'])
    assert prepared.context.query == query and prepared.required_tools == {'admet_predictor'}
    step, = workflow_steps(prepared.requirements)
    assert step.input_data == 'CCO' and 'property_calculator' in prepared.requirements.forbidden_tools


@pytest.mark.parametrize('excluded,conflict', [('CCN', False), ('OCC', True), ('', True)])
def test_scoped_descriptor_prohibition_cannot_be_overridden_for_an_equivalent_or_unbound_structure(excluded, conflict):
    from src.web.decision_request import DecisionAdmissionError
    from src.web.web_request import prepare_web_request
    from src.agent.scientific_session.web_requirements import workflow_steps
    query = f'不需要计算 {excluded} 的 logP；请给出 CCO 的分子量。'
    if conflict:
        with pytest.raises(DecisionAdmissionError):
            prepare_web_request({'message': query}, session_id='owner', trace_id='new')
        return
    prepared = prepare_web_request({'message': query}, session_id='owner', trace_id='new')
    step, = workflow_steps(prepared.requirements)
    assert step.tool_name == 'property_calculator' and 'CCO' in step.input_data and 'CCN' not in step.input_data
    assert prepared.context.query == query


def run_proposal(decision, *, timeout=6, subjects=None, catalog=None, query=None, rule_scope=None, **extra):
    class MainModel:
        async def decide(self, messages, **opts):
            self.messages = messages
            self.opts = opts
            self.calls += 1
            payload = json.loads(messages[-1]['content'])
            if rule_scope and 'rules_clause' in payload:
                scope, quote = rule_scope
                assert quote in payload['rules_clause']
                return SimpleNamespace(success=True, decision=proposal('select_rule_subject', {'scope': scope, 'quote': quote}))
            return SimpleNamespace(success=True, decision=decision)

    model = MainModel()
    model.calls = 0
    query = query or "这两个 CCO 和 CCN 哪个更容易拿来做先导？"
    result = asyncio.run(selection.propose_default_tool(model, mode="json", query=query,
        subjects=subjects if subjects is not None else {"smiles:1": "CCO", "smiles:2": "CCN"},
        catalog=catalog or {"drug_likeness_assessment": {"description": "Evaluate lead-likeness."}},
        input_limit=9000, timeout_seconds=timeout, **extra))
    return model, result


def proposal(tool, args):
    return ToolDecision(version="1", action="tool", tool_name=tool, arguments=args, purpose="Assess the candidates")


def test_single_tool_proposal_cannot_drop_a_named_operation_from_chat():
    catalog = {name: {"description": name} for name in ("property_calculator", "drug_likeness_assessment")}
    _, result = run_proposal(proposal("property_calculator", {"subject_ids": ["smiles:1"]}),
        query="请计算 CCO 的性质并检查 Lipinski。", subjects={"smiles:1": "CCO"}, catalog=catalog)
    assert result.tool_name == "plan_goal" and result.arguments == {}


def test_single_structured_call_preserves_original_request_and_binds_order():
    model, result = run_proposal(proposal("drug_likeness_assessment", {"subject_ids": ["smiles:2", "smiles:1"]}))
    assert result.arguments == {"smiles": ["CCN", "CCO"]}
    assert model.calls == 1 and model.opts["timeout_seconds"] <= 6 and 0 < model.opts["max_tokens"] <= 600
    assert model.opts["input_budget"]["max_chars"] == 9000
    prompt = json.loads(model.messages[-1]["content"])
    assert prompt["query"] == "这两个 CCO 和 CCN 哪个更容易拿来做先导？"
    assert set(prompt["catalog"]) == {"drug_likeness_assessment"}


def test_plan_catalog_only_marks_tools_with_goal_receipt_validation():
    catalog = {name: {"description": name} for name in
               ("property_calculator", "admet_predictor", "reverse_target_predictor")}
    model, _ = run_proposal(proposal("plan_goal", {}), catalog=catalog)
    request = json.loads(model.messages[-1]["content"])
    assert request['goal_tools'] == ['property_calculator', 'admet_predictor']


@pytest.mark.parametrize('modification', [
    {'value': 'CCN'}, {'field': 'toxicity'}, {'order': 'sort'}, {'request_ref': '强行凭空补充'},
    {'request_ref': '指出谁更亲脂'},
])
def test_unbound_display_cannot_add_metrics_or_guessed_winners(modification):
    display = dict(field='logp', order='max', request_ref='谁更重')
    display.update(modification)
    _, result = run_proposal(proposal('property_calculator', {
        'subject_ids': ['smiles:1','smiles:2'], 'display_extrema': [display]}),
        catalog={'property_calculator': {'description':'Descriptors'}},
        query='给出 CCO 和 CCN 的数值，谁更重？不要指出谁更亲脂。')
    assert isinstance(result, ClarifyDecision)


def test_legacy_display_matches_cannot_confirm_a_tie_without_raw_values():
    from src.web.property_comparison import descriptor_extrema
    rows = [dict(smiles=s, properties={'logp': 1.84}) for s in ('CO', 'CCO')]
    text, complete = descriptor_extrema(rows, [dict(field='logp', order='max')])
    assert not complete and '现有精度无法确认高低' in text[0]
    for row in rows:
        row['raw_properties'] = {'logp': 1.839723}
    text, complete = descriptor_extrema(rows, [dict(field='logp', order='max')])
    assert complete and 'CO、CCO并列' in text[0]


@pytest.mark.parametrize('query,ref,field,order', [
    ('给出 CCO 和 CCN 的数值，谁更重？不要指出谁更亲脂。', '谁更重', 'logp', 'max'),
    ('CCO 和 CCN，谁更轻？', '谁更轻', 'molecular_weight', 'max'),
    ('CCO 和 CCN，请列出分子量。', '请列出分子量', 'molecular_weight', 'max'),
])
def test_extrema_cannot_relabel_an_affirmative_clause_or_a_plain_list(query, ref, field, order):
    _, result = run_proposal(proposal('property_calculator', {'subject_ids':['smiles:1','smiles:2'],
        'display_extrema':[{'field':field,'order':order,'request_ref':ref}]}),
        catalog={'property_calculator':{'description':'Descriptors'}}, query=query)
    assert isinstance(result, ClarifyDecision) or not result.arguments.get('display_extrema')


@pytest.mark.parametrize("decision", [
    proposal("molecular_docking", {"subject_ids": ["smiles:1"]}),
    proposal("property_calculator", {"subject_ids": ["smiles:1"]}),
    proposal("drug_likeness_assessment", {"smiles": ["CCO"]}),
    proposal("drug_likeness_assessment", {"subject_ids": ["smiles:9"]}),
    proposal("drug_likeness_assessment", {"subject_ids": ["smiles:1", "smiles:1"]}),
    FinishDecision(version="1", action="finish", response_kind="scientific", text="done", evidence_ids=["unseen"]),
])
def test_invalid_or_unoffered_proposals_cannot_dispatch(decision):
    model, result = run_proposal(decision)
    assert model.calls == 1 and isinstance(result, ClarifyDecision)


@pytest.mark.parametrize("name,query", [
    ("admet_predictor", "CCO 能不能穿过血脑屏障？"),
    ("activity_predictor", "CCO 会对 BuChE 起作用吗？"),
    ("reverse_target_predictor", "CCO 可能和哪些蛋白打交道？"),
])
def test_colloquial_prediction_uses_only_an_offered_structure(name, query):
    catalog = {name: {"description": "Existing registered prediction"}}
    subjects = {"smiles:1": "CCO"}
    _, decision = run_proposal(proposal(name, {"subject_ids": ["smiles:1"]}),
        catalog=catalog, query=query, subjects=subjects)
    assert isinstance(decision, ToolDecision) and decision.arguments == {"smiles": ["CCO"]}
    for bad in (proposal(name, {"subject_ids": ["CCN"]}), proposal("plan_goal", {})):
        _, decision = run_proposal(bad, catalog=catalog, query=query, subjects=subjects)
        assert isinstance(decision, ClarifyDecision)


def test_expired_budget_makes_no_request():
    from src.web.decision_request import DecisionAdmissionError
    with pytest.raises(DecisionAdmissionError, match='task_deadline_exceeded'):
        run_proposal(proposal("drug_likeness_assessment", {"subject_ids": ["smiles:1"]}), timeout=0)


def test_provider_deadline_closes_the_selection_without_a_tool():
    class SlowModel:
        async def decide(self, *args, **options):
            await asyncio.Event().wait()

    from src.web.decision_request import DecisionAdmissionError
    with pytest.raises(DecisionAdmissionError, match='task_deadline_exceeded'):
        asyncio.run(selection.propose_default_tool(SlowModel(), mode='json', query='How heavy is CCO?',
            subjects={'smiles:1': 'CCO'}, catalog={'property_calculator': {'description': 'RDKit'}},
            input_limit=9000, timeout_seconds=0.03))


def test_smaller_configured_output_budget_is_preserved():
    model, _ = run_proposal(proposal("drug_likeness_assessment", {"subject_ids": ["smiles:1"]}), max_tokens=128)
    assert model.opts["max_tokens"] == 128


def test_dependent_read_only_request_hands_off_only_an_empty_plan_control():
    catalog = {name: {"description": desc} for name, desc in [
        ("property_calculator", "RDKit"), ("drug_likeness_assessment", "Evaluate lead-likeness.")]}
    _, select = run_proposal(proposal("plan_goal", {}), catalog=catalog)
    assert select.tool_name == "plan_goal" and select.arguments == {}
    _, invalid = run_proposal(proposal("plan_goal", {"steps": ["molecular_docking"]}), catalog=catalog)
    assert isinstance(invalid, ClarifyDecision)


@pytest.mark.parametrize("change,valid", [
    ({}, True), ({"field": "affinity"}, False), ({"order": "last"}, False),
    ({"subject_ids": ["smiles:1"]}, False), ({"subject_ids": ["smiles:2", "smiles:1"]}, False),
    ({"winner": "CCN"}, False),
])
def test_ranking_dependency_covers_all_original_subjects(change, valid):
    rule = {"field": "molecular_weight", "order": "min", "subject_ids": ["smiles:1", "smiles:2"], **change}
    catalog = {name: {"description": "read only"} for name in ("property_calculator", "drug_likeness_assessment")}
    _, select = run_proposal(proposal("plan_goal", {"dependency": rule}), catalog=catalog,
        query='比较 CCO 和 CCN，只对较轻的那个做 Lipinski。', rule_scope=('comparison', '较轻的那个'))
    if valid:
        assert select.arguments == {"dependency": {
            "field": "molecular_weight", "order": "min", "smiles": ["CCO", "CCN"]}}
    else:
        assert isinstance(select, ClarifyDecision)


@pytest.mark.parametrize("field,order", [("molecular_weight", "max"), ("logp", "min")])
def test_rank_declaration_cannot_reverse_explicit_rule_subject(field, order):
    catalog = {name: {"description": "read only"} for name in ("property_calculator", "drug_likeness_assessment")}
    rule = {"field": field, "order": order, "subject_ids": ["smiles:1", "smiles:2"]}
    _, select = run_proposal(proposal("plan_goal", {"dependency": rule}), catalog=catalog,
        query="先看看 CCO 和 CCN 哪个重，再只对较轻那个检查类药规则。", rule_scope=("comparison", "较轻那个"))
    assert isinstance(select, ClarifyDecision)


def test_model_cannot_narrow_an_explicit_whole_batch_rules_check():
    catalog = {name: {"description": "read only"} for name in ("property_calculator", "drug_likeness_assessment")}
    rule = {"field": "molecular_weight", "order": "min", "subject_ids": ["smiles:1", "smiles:2"]}
    _, decision = run_proposal(proposal("plan_goal", {"dependency": rule}), catalog=catalog,
        query="CCO 和 CCN 哪个更轻，再对两者分别做 Lipinski 规则检查。", rule_scope=("all", "两者"))
    assert isinstance(decision, ClarifyDecision)


@pytest.mark.parametrize(('scope', 'expected_batch'), [('all', ['CCO', 'CCN']), ('comparison', None)])
def test_batch_scope_needs_agreement_before_checking_every_input(scope, expected_batch):
    quote = '每个分子' if scope == 'all' else '偏向油相的那一份'
    query = f'比较 CCO 和 CCN 的亲油程度，给{quote}做 Lipinski 检查。'
    catalog = {name: {'description': 'read only'} for name in ('property_calculator', 'drug_likeness_assessment')}
    _, result = run_proposal(proposal('plan_goal', {'dependency': None}), catalog=catalog, query=query,
                             batch_rules=True, rule_scope=(scope, quote))
    if expected_batch:
        assert result.arguments == {'rule_batch': expected_batch}
    else:
        assert isinstance(result, ClarifyDecision)


def test_rule_only_catalog_can_check_every_row_but_cannot_measure_a_winner():
    catalog = {'drug_likeness_assessment': {'description': 'check rules'}}
    _, all_rows = run_proposal(proposal('plan_goal', {'dependency': None}), catalog=catalog,
        query='给 CCO 和 CCN 两者都做 Lipinski。', batch_rules=True, rule_scope=('all', '两者'))
    assert all_rows.arguments == {'rule_batch': ['CCO', 'CCN']}
    rank = {'field': 'logp', 'order': 'max', 'subject_ids': ['smiles:1', 'smiles:2']}
    _, winner = run_proposal(proposal('plan_goal', {'dependency': rank}), catalog=catalog,
        query='给 CCO 和 CCN 里偏向油相的那份做 Lipinski。', batch_rules=True,
        rule_scope=('comparison', '偏向油相的那份'))
    assert isinstance(winner, ClarifyDecision)


def test_unrequested_ranking_cannot_add_a_lipinski_check_to_a_plain_table():
    catalog = {name: {'description': 'read only'} for name in ('property_calculator', 'drug_likeness_assessment')}
    rule = {'field': 'logp', 'order': 'max', 'subject_ids': ['smiles:1', 'smiles:2']}
    _, decision = run_proposal(proposal('plan_goal', {'dependency': rule}), catalog=catalog,
                               query='把 CCO 和 CCN 的亲油程度列成表。')
    assert isinstance(decision, ClarifyDecision)


def test_web_target_description_covers_real_function_lookup():
    from src.web.goal_tools import GoalTools

    registry = SimpleNamespace(resolve=lambda name, **k: SimpleNamespace(
        spec=SimpleNamespace(description=name, side_effects='none'), health=lambda: {"available": True}))
    model, result = run_proposal(proposal("target_database_search", {"subject_ids": ["uniprot:1"]}),
        catalog=GoalTools(registry).catalog, query="P02768 平时做什么？", subjects={"uniprot:1": "P02768"})
    prompt = json.loads(model.messages[-1]["content"])
    assert "function" in prompt["catalog"]["target_database_search"]["description"].lower()
    assert result.arguments == {"uniprot_ids": ["P02768"]}


@pytest.mark.parametrize('slots,accepted', [
    (['uniprot:1', 'uniprot:2'], True), (['uniprot:1'], False),
    (['uniprot:2', 'uniprot:1'], False), (['uniprot:1', 'uniprot:1'], False),
    (['uniprot:1', 'uniprot:3'], False),
])
def test_target_selection_covers_the_whole_original_order(slots, accepted):
    query = 'P02768 和 P01308 在体内各自忙些什么？'
    _, result = run_proposal(proposal('target_database_search', {'subject_ids': slots}),
        subjects=selection.selection_subjects(query), query=query,
        catalog={'target_database_search': {'description': 'UniProt lookup'}})
    if accepted:
        assert isinstance(result, ToolDecision) and result.arguments == {'uniprot_ids': ['P02768', 'P01308']}
    else:
        assert isinstance(result, ClarifyDecision)


@pytest.mark.parametrize('query', [
    'P02768 和 P01308 在体内忙些什么？这一轮只查第二个。',
    'P02768 和 P01308，后者在体内忙些什么？',
    'P02768 和 P01308，我只想知道后者在体内忙些什么？',
    'P02768、P01308、P00533、P04637、P24941、P15056 各自忙些什么？',
])
def test_unrepresentable_target_scope_does_not_dispatch_all_offered_ids(query):
    subjects = selection.selection_subjects(query)
    _, result = run_proposal(proposal('target_database_search', {'subject_ids': list(subjects)}),
        subjects=subjects, query=query, catalog={'target_database_search': {'description': 'UniProt lookup'}})
    assert isinstance(result, ClarifyDecision)


@pytest.mark.parametrize('subjects,value,accepted', [
    ({'uniprot:1': 'P02768'}, 'P02768', True),
    ({'uniprot:1': 'P02768'}, 'P01308', False),
    ({'uniprot:1': 'P02768', 'uniprot:2': 'P02768'}, 'P02768', False),
    ({'uniprot:1': 'P02768', 'smiles:1': 'CCO'}, 'CCO', False),
])
def test_literal_accession_must_match_one_offered_target(subjects, value, accepted):
    _, result = run_proposal(proposal('target_database_search', {'subject_ids': [value]}),
        subjects=subjects, catalog={'target_database_search': {'description': 'Lookup a UniProt accession'}})
    if accepted:
        assert isinstance(result, ToolDecision) and result.arguments == {'uniprot_ids': [value]}
    else:
        assert isinstance(result, ClarifyDecision)


@pytest.mark.parametrize("field,rows,unit,valid", [
    ("molecular_weight", [2, 1], "g/mol", True), ("logp", [1, 2], "logP", True),
    ("logp", [0, 2], "logP", False), ("molecular_weight", [1, 1], "Da", False),
    ("molecular_weight", [1, 3], "Da", False), ("logp", [1, 2], "kg", False),
    ("molecular_weight", [1, 2], "logP", False), ("affinity", [1, 2], "Da", False),
])
def test_compare_decision_uses_only_current_descriptor_table(field, rows, unit, valid):
    table = {"selected_smiles": "CCN", "rows": [
        {"smiles": "CCO", "molecular_weight": 46.07, "logp": -0.001},
        {"smiles": "CCN", "molecular_weight": 45.08, "logp": -0.04}]}
    args = {"field": field, "rows": rows, "unit": unit}
    model, result = run_proposal(proposal("compare_recorded_values", args),
        query="刚刚那个和第一个，数值差在哪儿？", subjects={}, descriptor_table=table)
    assert model.calls == 1
    prompt = json.loads(model.messages[-1]["content"])
    assert prompt["descriptor_table"] == table and not prompt["subjects"]
    assert isinstance(result, ToolDecision if valid else ClarifyDecision)
    if valid:
        assert result.arguments == args
    _, blocked = run_proposal(proposal("plan_goal", {}), subjects={}, descriptor_table=table)
    assert isinstance(blocked, ClarifyDecision)


def test_direct_chat_and_clarification_need_no_scientific_calls():
    for d in (FinishDecision(version="1", action="finish", response_kind="chat", text="好的。", evidence_ids=[]),
              ClarifyDecision(version="1", action="clarify", question="想看哪一项？", missing_fields=["scope"])):
        _, result = run_proposal(d)
        assert result == d


@pytest.mark.parametrize('query', [
    'What are the molecular weights of CCO and I please?',
    'Could I calculate the weight of SMILES: CCO invalid_suffix',
    'I CCO invalid_suffix',
    'I CCO',
    'Calculate the molecular weight of SMILES: I',
    'Could I train and save a model for CCO?',
])
def test_literal_or_unavailable_structure_cannot_be_reinterpreted_as_a_word(query):
    assert selection.fresh_atom_candidates(query) is None


def test_fresh_word_review_keeps_a_separate_atom_and_an_ordered_list():
    query = 'Could I get molecular weights for CCN and C?'
    values, spans = selection.fresh_atom_candidates(query)
    assert list(spans.values()) == ['I']
    _, bound = selection.bind_prose_words(query, values, spans, ['I'])
    assert list(bound.values()) == ['CCN', 'C']


@pytest.mark.parametrize(('query', 'expected'), [
    ('Could I calculate the molecular weight of SMILES: I', ['I']),
    ('Could I calculate molecular weights for CCO and I please?', ['CCO', 'I']),
    ('Could I get the molecular weight of `I` please?', ['I']),
    ('Could I get the values?\nI\nCCO', ['I', 'CCO']),
    ('Could I get molecular weights for CCN and I and I please?', ['CCN', 'I', 'I']),
])
def test_only_the_prose_occurrence_is_removed(query, expected):
    values, spans = selection.fresh_atom_candidates(query)
    assert list(spans.items()) == [(query.index(' I ') + 1, 'I')]
    _, subjects = selection.bind_prose_words(query, values, spans, ['I'])
    assert list(subjects.values()) == expected
