from dataclasses import replace
import json

import pytest

from src.agent.tooling.factory import build_tool_registry
from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment
from src.agent.tools.property_calculator import PropertyCalculator


def test_unloaded_admet_catalog_uses_the_configured_worker_package_metadata(tmp_path, monkeypatch):
    from src.admet.predictor import ADMETPredictor
    from src.web.goal_tools import GoalTools

    executable = tmp_path / 'Scripts' / 'python.exe'
    executable.parent.mkdir()
    executable.touch()
    packages = tmp_path / 'Lib' / 'site-packages'
    dist_info = packages / 'admet_ai-1.4.0.dist-info'
    dist_info.mkdir(parents=True)
    (dist_info / 'METADATA').write_text('Name: admet-ai\nVersion: 1.4.0\n', encoding='utf-8')
    data = packages / 'admet_ai' / 'resources' / 'data' / 'admet.csv'
    data.parent.mkdir(parents=True)
    data.write_text('id,name\nSolubility_AqSolDB,Aqueous Solubility\nHIA_Hou,Intestinal Absorption\n', encoding='utf-8')
    monkeypatch.setenv('ADMET_AI_PYTHON', str(executable))
    predictor = ADMETPredictor()
    registry = build_tool_registry([predictor])
    try:
        assert GoalTools(registry).catalog['admet_predictor']['endpoint_ids'] == ['Solubility_AqSolDB', 'HIA_Hou']
        assert predictor.backend is None
    finally:
        registry.close()


@pytest.fixture
def tools():
    from src.web.goal_tools import GoalTools
    registry = build_tool_registry([PropertyCalculator(), DrugLikenessAssessment()])
    try:
        yield GoalTools(registry)
    finally:
        registry.close()


def test_ordinary_property_batch_is_reusable_only_for_its_owner_revision_and_version(tools):
    from src.web.goal_delivery import inherit_property_batch
    from src.web.goal_planning import GoalState
    from src.web.property_comparison import accepted_batch_property_evidence
    values = ['CCO', 'CCN']
    adapter = tools.registry.resolve('property_calculator')
    item = adapter.execute({'query': '\n'.join(values)})
    result = {'trace_id': 'prior', 'tool_result_sequence': [
        dict(tool_name=item.tool_name, success=True, status='succeeded', data=item.data,
             provenance=dict(tool_name=item.tool_name, demo_mode=False, fallback_used=False,
                             input_digest='verified-input', tool_version=adapter.spec.version),
             quality={'evidence_id': 'prior-result', 'validated': True})]}
    batch = accepted_batch_property_evidence(result, '比较 CCO 和 CCN 的分子量。', 'owner')
    query = '只给较轻的那个查 Lipinski 规则。'
    def restore(history, owner='owner', goal=query):
        state = GoalState(goal)
        inherit_property_batch(state, history, owner, tools)
        return state
    history = [{'batch_property_evidence': batch}]
    state = restore(history)
    step = tools.bind('property_calculator', {'smiles': values}, user_texts=values)
    record = state.previous[step.key]
    assert record['source_evidence_id'] == 'prior-result' and record['arguments']['smiles'] == values
    assert [r['raw_properties'] for r in record['facts']] == [r['raw_properties'] for r in item.data]
    assert list(state.rank_subjects.values()) == values
    for goal in ('按质量从低到高排，排头那一行送去做 Lipinski。', '这张表有几行就给我做几份成药性评估。'):
        assert list(restore(history, goal=goal).rank_subjects.values()) == values
    assert list(restore(history, goal='给第二个查 Lipinski。').rank_subjects.values()) == values
    for goal in ('如果分子量大于 40 Da 才查 Lipinski。', '只解释 Lipinski 的含义。',
                 '先别做 Lipinski。', '说说足球规则。', '对这批做 ADMET 和 Lipinski。', '训练后保存 Lipinski 模型。'):
        assert restore(history, goal=goal).rank_subjects is None
    assert not restore(history, 'other').previous
    from src.web.property_rows import selected_property_evidence
    selected = [{'batch_property_evidence': batch, 'property_evidence': selected_property_evidence(batch, 2)}]
    assert restore(selected, goal='给它查 Lipinski。').rank_subjects is None
    assert not restore(history + [{}]).previous
    assert not restore(history, goal='比较 CO 和 CCC，给较轻者查规则。').previous
    assert not restore([{'batch_property_evidence': {**batch, 'tool_version': 'retired'}}]).previous


def test_goal_catalog_and_dispatch_use_only_healthy_readonly_registry_capabilities(monkeypatch):
    from src.web.default_tool_selection import chat_tool_catalog
    from src.web.goal_tools import GoalTools
    from src.admet.predictor import ADMETPredictor
    from test_admet_ai_integration import FakeBackend
    model = FakeBackend()
    detector = ADMETPredictor(backend=model)
    registry = build_tool_registry([detector])
    try:
        tools = GoalTools(registry)
        adapter = registry.resolve('admet_predictor', require_available=False)
        assert tools.catalog['admet_predictor'] == chat_tool_catalog(registry)['admet_predictor']
        assert detector.description in tools.catalog['admet_predictor']['description']
        values = ['CCN', 'CCO']
        step = tools.bind('admet_predictor', {'smiles': values}, user_texts=values)
        assert json.loads(step._input_json) == {'query': {'smiles': values}}
        assert not model.calls
        result = tools.execute(step)
        assert result['ok'] and [row['smiles'] for row in result['facts']] == values
        assert result['facts'][1]['admet']['endpoints']['HIA_Hou']['value'] == .91
        assert model.calls == [(values, ['molecule-001', 'molecule-002'])]
        for field in ('weights_id', 'data_version'):
            assert result['facts'][1]['admet'][field] == getattr(model, field)
        with pytest.raises(ValueError):
            tools.bind('admet_predictor', {'smiles': ['CO']}, user_texts=values)
        for kind in ('unavailable', 'side_effects'):
            with monkeypatch.context() as patch:
                if kind == 'unavailable':
                    patch.setattr(adapter, 'health', lambda: {'available': False})
                else:
                    patch.setattr(adapter, 'spec', replace(adapter.spec, side_effects='filesystem'))
                assert 'admet_predictor' not in tools.catalog
                assert 'admet_predictor' not in chat_tool_catalog(registry)
                with pytest.raises(ValueError):
                    tools.bind('admet_predictor', {'smiles': values}, user_texts=values)
                assert not tools.execute(step)['ok']
        assert len(model.calls) == 1
    finally:
        registry.close()


@pytest.mark.parametrize('change', ['swapped_rows', 'wrong_molecule_id', 'wrong_weights',
                                    'wrong_data_version', 'wrong_input_digest', 'wrong_evidence', 'partial'])
def test_admet_goal_requires_complete_matching_model_evidence(change, monkeypatch):
    from src.admet.predictor import ADMETPredictor
    from src.agent.evidence import EvidenceLedger
    from src.web.goal_tools import GoalTools
    from test_admet_ai_integration import FakeBackend
    model = FakeBackend(fail_ids={'molecule-002'} if change == 'partial' else None)
    registry = build_tool_registry([ADMETPredictor(backend=model)])
    try:
        tools = GoalTools(registry)
        adapter = registry.resolve('admet_predictor', require_available=False)
        original = adapter.execute
        def changed_result(*args, **kwargs):
            result = original(*args, **kwargs)
            if change == 'swapped_rows':
                result.data.reverse()
            elif change == 'wrong_molecule_id':
                result.data[0]['molecule_id'] = 'foreign'
            elif change in ('wrong_weights', 'wrong_data_version'):
                field = 'weights_id' if change == 'wrong_weights' else 'data_version'
                result.data[0]['admet'][field] = 'sha256:' + '0' * 64
            elif change == 'wrong_input_digest':
                result.provenance = replace(result.provenance, input_digest='0' * 64)
            elif change == 'wrong_evidence':
                result.evidence = []
            result.provenance = replace(result.provenance, output_digest=EvidenceLedger.output_digest(result.data))
            return result
        monkeypatch.setattr(adapter, 'execute', changed_result)
        values = ['CCO', 'CCN']
        step = tools.bind('admet_predictor', {'smiles': values}, user_texts=values)
        receipt = tools.execute(step)
        assert not receipt['ok'] and not receipt['facts']
        assert len(model.calls) == 1
    finally:
        registry.close()


def test_bound_molecular_action_uses_complete_original_fields_and_exact_batch_identity(tools):
    source = ["给乙醇（SMILES: CCO）和 CCN 做性质分析。"]
    values = ["CCO", "CCN"]
    def bind(values):
        return tools.bind("property_calculator", {"smiles": values}, user_texts=source)
    step = bind(values)
    values.reverse()
    assert step.arguments == {"smiles": ["CCO", "CCN"]}
    assert step.key != bind(values).key
    assert step.key == bind(["CCO", "CCN"]).key
    assert step.key != tools.bind("drug_likeness_assessment", step.arguments, user_texts=source).key
    with pytest.raises(ValueError):
        bind(["CO"])
    adapter = tools.registry.resolve("property_calculator")
    adapter.spec = replace(adapter.spec, version="2")
    assert bind(["CCO", "CCN"]).key != step.key
    assert not tools.execute(step)["ok"]


@pytest.mark.parametrize("source", ["CCO_suffix", "CCO?broken", "CCO.CCN.", "(CCO)broken", "https://example.org/CCO"])
def test_does_not_bind_partial_molecule_or_url(tools, source):
    with pytest.raises(ValueError):
        tools.bind("property_calculator", {"smiles": ["CCO"]}, user_texts=[source])


def test_actual_readonly_adapters_return_verified_values_and_identities(tools):
    args = {"smiles": ["CCN", "CCO"]}
    for tool in ("property_calculator", "drug_likeness_assessment"):
        step = tools.bind(tool, args, user_texts=["比较 CCN 和 CCO。"])
        outcome = tools.execute(step)
        assert outcome["ok"], outcome
        assert [row["smiles"] for row in outcome["facts"]] == args["smiles"]
        assert outcome["tool_name"] == tool and outcome["tool_version"] == step.version
        assert outcome["provenance"]["input_digest"] == step.key
        assert len(outcome["provenance"]["output_digest"]) == 64
        if tool == "property_calculator":
            assert outcome["facts"][1]["molecular_weight"] == pytest.approx(46.07, abs=.01)
            assert "Da" in outcome["message"] and "logP" in outcome["message"]
        else:
            assert outcome["facts"][0]["lipinski_violations"] == 0
            assert "Lipinski" in outcome["message"]


@pytest.mark.parametrize("name", ["property_calculator", "drug_likeness_assessment"])
def test_equivalent_and_repeated_user_rows_keep_their_literal_order(tools, name):
    values = ["CCO", "OCC", "CCO", "CC(O)C"]
    step = tools.bind(name, {"smiles": values}, user_texts=["Compare (CCO), OCC；CCO、CC(O)C."])
    result = tools.execute(step)
    assert result["ok"], result
    assert [row["smiles"] for row in result["facts"]] == values


def test_partial_or_changed_row_never_becomes_a_reusable_receipt(tools, monkeypatch):
    adapter = tools.registry.resolve("property_calculator")
    original = adapter.execute
    def incomplete(*args, **kwargs):
        result = original(*args, **kwargs)
        result.data.pop()
        return result
    monkeypatch.setattr(adapter, "execute", incomplete)
    step = tools.bind("property_calculator", {"smiles": ["CCO","CCN"]}, user_texts=["CCO、CCN"])
    assert tools.execute(step)["ok"] is False


def test_one_failed_descriptor_keeps_other_verified_goal_rows(tools, monkeypatch):
    tool = tools.registry.resolve("property_calculator").tool
    calculate = tool.calculate_properties
    monkeypatch.setattr(tool, "calculate_properties", lambda s, **kw: None if s == "CCN" else calculate(s, **kw))
    step = tools.bind("property_calculator", {"smiles": ["CCO", "CCN", "CO"]}, user_texts=["CCO、CCN、CO"])
    result = tools.execute(step)
    assert not result["ok"] and [row["smiles"] for row in result["facts"]] == ["CCO", "CO"]
    assert result["provenance"]["input_digest"] == step.key
    assert "第 2 项 CCN" in result["message"] and "46.07" in result["message"]


def test_conflicting_provenance_cannot_be_rebound_as_a_verified_result(tools, monkeypatch):
    from src.agent.contracts import ToolProvenance
    adapter = tools.registry.resolve("property_calculator")
    original = adapter.execute
    def wrong_digest(*args, **kwargs):
        result = original(*args, **kwargs)
        result.provenance = ToolProvenance(adapter.spec.name, adapter.spec.version, output_digest="0" * 64)
        return result
    monkeypatch.setattr(adapter, "execute", wrong_digest)
    step = tools.bind("property_calculator", {"smiles": ["CCO"]}, user_texts=["CCO"])
    assert not tools.execute(step)["ok"]


def test_revision_after_submit_before_worker_start_suppresses_old_producer(tools, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from src.agent.tooling import adapters

    queued, release, invoked = Event(), Event(), Event()
    class QueuedExecutor(ThreadPoolExecutor):
        def submit(self, fn, *args):
            def start():
                queued.set()
                assert release.wait(5)
                return fn(*args)
            return super().submit(start)
    monkeypatch.setattr(adapters, "ThreadPoolExecutor", QueuedExecutor)
    adapter = tools.registry.resolve("property_calculator")
    monkeypatch.setattr(adapter.tool, "execute", lambda query: invoked.set())
    step = tools.bind("property_calculator", {"smiles": ["CCO"]}, user_texts=["CCO"])
    with ThreadPoolExecutor(1) as outer:
        work = outer.submit(tools.execute, step, dispatch_guard=lambda: not release.is_set())
        try:
            assert queued.wait(2)
        finally:
            release.set()
        assert work.result(timeout=3) is None
    assert not invoked.is_set()


def test_lookup_uses_verified_accession_and_exposes_only_structure_facts():
    from src.web.goal_tools import GoalTools
    class Lookup:
        name = "target_database_search"
        accession = "P06276"
        def execute(self, payload):
            assert payload == {"query": {"uniprot_id": "P06276"}, "resolution_limit": 20}
            return dict(tool_name=self.name, success=True, status="resolved", data=[dict(
                uniprot_id=self.accession, gene_symbol="BCHE", source="UniProt", structure_count=2,
                recommended_structures=[dict(structure_id="6SAM", source="RCSB_PDB", structure_type="experimental",
                    resolution=1.9, local_file_path="private.txt")])])
    lookup = Lookup()
    registry = build_tool_registry([lookup])
    try:
        goal = GoalTools(registry)
        args = {"uniprot_id": "P06276"}
        for source in ["XP06276", "https://example.org/P06276", "P06276-2"]:
            with pytest.raises(ValueError):
                goal.bind(lookup.name, args, user_texts=[source])
        for name, unsupported in [("admet_predictor", {"smiles": ["CCO"]}),
                                  (lookup.name, {"pdb_id": "6SAM"}), (lookup.name, {"uniprot_id": "6SAM"})]:
            with pytest.raises(ValueError):
                goal.bind(name, unsupported, user_texts=["验算 CCO 的 ADMET，读取 PDB 6SAM"])
        step = goal.bind(lookup.name, args, user_texts=["查 UniProt:P06276 的结构"])
        result = goal.execute(step)
        assert result["ok"], result
        assert result["facts"][0]["experimental_structure_preview"] == [{"pdb": "6SAM", "resolution_A": 1.9}]
        assert "private.txt" not in str(result)
        lookup.accession = "P15056"
        assert not goal.execute(step)["ok"]
    finally:
        registry.close()


def test_accession_with_many_structures_reuses_verified_experimental_metrics(monkeypatch):
    from src.agent.tools.target_database_tool import TargetDatabaseTool
    from src.web.goal_tools import GoalTools

    class Service:
        def search_targets(self, query, **kwargs):
            assert query == "P06276"
            return {"status": "resolved", "results": [{"target_id": 1, "uniprot_id": query,
                    "gene_symbol": "BCHE", "source": "UniProt", "structure_count": 25}]}

        def get_target_structures(self, target_id):
            return {"structures": [dict(structure_id=f"1A{i:02}", source="RCSB_PDB",
                    structure_type="experimental", resolution=3 - i / 100) for i in range(25)]}

    lookup = TargetDatabaseTool()
    monkeypatch.setattr(lookup, "_get_service", lambda: Service())
    registry = build_tool_registry([lookup])
    try:
        goal = GoalTools(registry)
        step = goal.bind(lookup.name, {"uniprot_id": "P06276"}, user_texts=["Retrieve P06276."])
        result = goal.execute(step)
        assert result["ok"], result
        fact, = result["facts"]
        assert fact["structure_count"] == fact["comparable_structure_count"] == 25
        assert len(fact["experimental_structure_preview"]) == 20
        assert fact["experimental_structure_preview"][0] == {"pdb": "1A24", "resolution_A": 2.76}
    finally:
        registry.close()


@pytest.mark.parametrize("count,expected_ok", [(2, True), (3, False)])
def test_complete_fresh_accession_cache_without_local_target_id(monkeypatch, count, expected_ok):
    from src.agent.tools.target_database_tool import TargetDatabaseTool
    from src.web.goal_tools import GoalTools

    class Service:
        def search_targets(self, query, **kwargs):
            rows = [dict(structure_id=pdb, source="RCSB_PDB", structure_type="experimental",
                         resolution=value, stale=False) for pdb, value in [("1ABC", 2.5), ("2ABC", 2.0)]]
            return {"status": "resolved", "results": [{"target_id": None, "uniprot_id": query,
                    "structure_evidence_status": "fresh", "structures_stale": False, "source": "UniProt",
                    "structure_count": count, "recommended_structures": rows}]}

    lookup = TargetDatabaseTool()
    monkeypatch.setattr(lookup, "_get_service", lambda: Service())
    registry = build_tool_registry([lookup])
    try:
        tools = GoalTools(registry)
        result = tools.execute(tools.bind(lookup.name, {"uniprot_id": "P06276"}, user_texts=["P06276"]))
        assert result["ok"] is expected_ok
        if expected_ok:
            fact, = result["facts"]
            assert fact["comparable_structure_count"] == 2
            assert [r["pdb"] for r in fact["experimental_structure_preview"]] == ["2ABC", "1ABC"]
    finally:
        registry.close()
