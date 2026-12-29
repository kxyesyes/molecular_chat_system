"""Real RDKit descriptors and synthetic rule-boundary presentation regressions."""
from copy import deepcopy

import pytest
from rdkit import Chem
from rdkit.Chem import Crippen, Descriptors, Lipinski, QED

from src.agent.tools.property_calculator import PropertyCalculator


SMILES = ("CCO", "CCN", "CC(=O)Oc1ccccc1C(=O)O")
RULE_LIMITS = {
    "molecular_weight": 500, "logp": 5, "hba": 10, "hbd": 5,
    "tpsa": 140, "rotatable_bonds": 10,
}
UNSUPPORTED = (
    "口服药物潜力", "口服药物性质", "综合成药潜力", "预测具有较好的药物性质",
    "口服吸收可能", "良好的膜透过性", "合理的生物利用度", "影响膜透过性",
    "细胞膜透过可能", "膜透过性可能受限", "选择性可能不足", "水溶性差",
    "构象稳定性可能较差", "通常是可接受的", "需显著结构改造", "需结构优化",
)


@pytest.fixture
def calculator():
    return PropertyCalculator()


def boundary_props(**changes):
    # Deliberately synthetic: these values only exercise prose thresholds.
    return {"molecular_formula": "synthetic fixture", "qed": 0.5,
            **RULE_LIMITS, **changes}


def prose_surfaces(calculator, props):
    return (
        calculator.format_properties("synthetic fixture", props),
        calculator._generate_brief_reasoning(props),
        calculator._generate_interpretation("synthetic fixture", props),
        calculator._generate_drug_chemistry_suggestions(props),
    )


def assert_bounded(text):
    assert "描述符" in text
    assert "启发式筛选" in text
    assert "不构成实验" in text
    assert not any(claim in text for claim in UNSUPPORTED)


def test_threshold_uses_same_unrounded_rdkit_descriptor_across_tools(calculator):
    from src.agent.tools.drug_likeness_assessment import DrugLikenessAssessment

    smiles = "Clc1cc(N)cnc1CCCCCCCCCC"
    raw = Crippen.MolLogP(Chem.MolFromSmiles(smiles))
    assert 5 < raw < 5.0005
    result = calculator.execute(f"SMILES: {smiles}")
    assert "违反 1 项" in result["reasoning"]
    rules = DrugLikenessAssessment().assess_drug_likeness(smiles)["lipinski_rule_of_five"]
    assert rules["violations"] == ["logp"]
    row = result["data"][0]
    assert row["properties"]["logp"] == 5
    assert row["raw_properties"]["logp"] == raw
    from src.web.property_constraints import property_constraint_report
    text, incomplete = property_constraint_report("判断 logP 不超过 5。", [row])
    assert not incomplete and '不满足' in text
    old_row = {'smiles': smiles, 'properties': row['properties']}
    text, incomplete = property_constraint_report("判断 logP 不超过 5。", [old_row])
    assert incomplete and '舍入精度不足' in text


@pytest.mark.parametrize("legacy", [False, True])
def test_batch_logp_followup_distinguishes_raw_values_from_rounded_ties(legacy):
    from src.web.displayed_science import read_displayed
    from src.web.web_business import WebTurnProjection
    rows = []
    for smiles in ('Cc1cc(O)cc(F)c1', 'CCc1cc(N)cc(OC)c1'):
        logp = Crippen.MolLogP(Chem.MolFromSmiles(smiles))
        row = {'smiles': smiles, 'logp': round(logp, 3)}
        if not legacy:
            row['raw_properties'] = {'logp': logp}
        rows.append(row)
    record = dict(session_id='test', trace_id='trace', evidence_id='property', rows=rows)
    view = WebTurnProjection('这批分子哪个 logP 更高？', 'test', [dict(agent_used=True, batch_property_evidence=record)])
    answer = read_displayed(view, dict(source='descriptors', scope='existing', operation='highest',
                                       field='logp', reviewed_column=('highest', 'logp'), positions=[], remaining='', include_values=True))
    if legacy:
        assert answer['status'] == 'partial' and '精度不足以确认高低' in answer['content']
    else:
        assert answer['status'] == 'completed' and 'CCc1cc(N)cc(OC)c1` 的计算LogP更高' in answer['content']
        assert '8e-05' in answer['content']


@pytest.mark.parametrize("smiles", SMILES)
def test_real_descriptor_values_and_legacy_schema_are_unchanged(calculator, smiles):
    mol = Chem.MolFromSmiles(smiles)
    expected = {
        "molecular_formula": Chem.rdMolDescriptors.CalcMolFormula(mol),
        "molecular_weight": round(Descriptors.MolWt(mol), 2),
        "logp": round(Crippen.MolLogP(mol), 3),
        "hba": Lipinski.NumHAcceptors(mol),
        "hbd": Lipinski.NumHDonors(mol),
        "tpsa": round(Descriptors.TPSA(mol), 2),
        "rotatable_bonds": Lipinski.NumRotatableBonds(mol),
        "qed": round(QED.qed(mol), 3),
    }
    assert calculator.calculate_properties(smiles) == expected
    result = calculator.execute(f"SMILES: {smiles}")
    assert result["success"], result["message"]
    row, = result["data"]
    assert row["smiles"] == smiles and row["properties"] == expected
    assert row["raw_properties"]["logp"] == Crippen.MolLogP(mol)
    assert {"success", "data", "formatted", "reasoning", "message"} <= result.keys()
    assert_bounded(result["formatted"])
    assert_bounded(result["reasoning"])


def test_agent_property_adapter_reuses_molecular_design_core(monkeypatch, calculator):
    from src.molecular_design import chemistry

    calls = []

    def fake_calculate_properties(smiles):
        calls.append(smiles)
        return {
            "success": True,
            "properties": {
                "molecular_formula": "C2H6O",
                "mw": 46.069,
                "logp": -0.001,
                "tpsa": 20.23,
                "hbd": 1,
                "hba": 1,
                "rotbonds": 0,
                "qed": 0.4062,
                "fsp3": 1.0,
                "sa_score": None,
            },
            "goals": {"items": []},
            "property_status": {"sa_score": "unavailable"},
        }

    monkeypatch.setattr(chemistry, "calculate_properties", fake_calculate_properties)

    assert calculator.calculate_properties("CCO") == {
        "molecular_formula": "C2H6O",
        "molecular_weight": 46.07,
        "logp": -0.001,
        "hba": 1,
        "hbd": 1,
        "tpsa": 20.23,
        "rotatable_bonds": 0,
        "qed": 0.406,
    }
    assert calls == ["CCO"]


@pytest.mark.parametrize("invalid_qed", [-0.01, 1.01, float("nan"), float("inf")])
def test_calculate_properties_rejects_invalid_qed_instead_of_clamping(
    calculator, monkeypatch, invalid_qed
):
    monkeypatch.setattr(QED, "qed", lambda _mol: invalid_qed)

    assert calculator.calculate_properties("CCO") is None


def test_batch_reasoning_and_each_report_are_bounded(calculator):
    result = calculator.execute("\n".join(f"SMILES: {s}" for s in SMILES))
    assert result["success"]
    assert [row["smiles"] for row in result["data"]] == list(SMILES)
    assert_bounded(result["reasoning"])
    for report in result["formatted"].split("## 🧬")[1:]:
        assert_bounded(report)
    assert result["formatted"].count("RDKit") >= len(SMILES)


@pytest.mark.parametrize("smiles", SMILES)
def test_single_report_does_not_repeat_summary_or_disclaimer(calculator, smiles):
    result = calculator.execute(f"SMILES: {smiles}")
    assert result["success"]
    props = result["data"][0]["properties"]
    summary = calculator._assess_lipinski_rules(props)["overall_assessment"]
    assert result["formatted"].count(summary) == 1
    assert result["formatted"].count("不构成实验") == 1
    # The standalone legacy helper still supplies a complete bounded interpretation.
    assert summary in calculator._generate_interpretation(smiles, props)


@pytest.mark.parametrize("changes, lipinski_count, veber_count", [
    ({}, 0, 0),
    *[({key: limit + 1}, int(key not in ("tpsa", "rotatable_bonds")),
       int(key in ("tpsa", "rotatable_bonds"))) for key, limit in RULE_LIMITS.items()],
    ({key: limit + 1 for key, limit in RULE_LIMITS.items()}, 4, 2),
])
def test_four_lipinski_rules_are_separate_from_two_veber_checks(
    calculator, changes, lipinski_count, veber_count,
):
    props = boundary_props(**changes)
    assessment = calculator._assess_lipinski_rules(props)
    assert {"detailed_assessment", "overall_assessment", "violations_count"} <= assessment.keys()
    assert assessment["violations_count"] == lipinski_count
    assert f"Lipinski Ro5：已评估 4/4 项，违反 {lipinski_count} 项" in assessment["overall_assessment"]
    assert f"Veber：已评估 2/2 项，违反 {veber_count} 项" in assessment["overall_assessment"]
    assert "可旋转键" in assessment["detailed_assessment"]
    for text in prose_surfaces(calculator, props):
        assert assessment["overall_assessment"] in text


@pytest.mark.parametrize("key", RULE_LIMITS)
@pytest.mark.parametrize("missing", ["absent", "none"])
def test_missing_rule_input_is_explicit_and_never_complete_pass(calculator, key, missing):
    props = boundary_props()
    if missing == "absent":
        props.pop(key)
    else:
        props[key] = None
    before = deepcopy(props)
    assessment = calculator._assess_lipinski_rules(props)
    assert "缺失" in assessment["detailed_assessment"]
    assert "不完整" in assessment["overall_assessment"]
    assert "不能判定全部符合" in assessment["overall_assessment"]
    coverage = "Veber：已评估 1/2 项" if key in ("tpsa", "rotatable_bonds") else "Lipinski Ro5：已评估 3/4 项"
    assert coverage in assessment["overall_assessment"]
    for text in prose_surfaces(calculator, props):
        assert_bounded(text)
        assert assessment["overall_assessment"] in text
    assert props == before


@pytest.mark.parametrize("changes", [
    {"molecular_weight": value} for value in (100, 160, 501)
] + [{"logp": value} for value in (-1.0, 0.0, 3.0, 5.0, 6.0)]
  + [{"tpsa": value} for value in (0, 19, 20, 60, 100, 141)]
  + [{"qed": value} for value in (0.0, 0.29, 0.3, 0.49, 0.5, 0.74, 0.75, 1.0)]
  + [{"hbd": 6}, {"hba": 11}, {"hbd": 6, "hba": 11}, {"rotatable_bonds": 11}])
def test_all_legacy_suggestion_branches_remain_descriptor_only(calculator, changes):
    for text in prose_surfaces(calculator, boundary_props(**changes)):
        assert_bounded(text)


def test_descriptor_table_is_separate_from_rule_screening(calculator):
    report = calculator.format_properties("CCO", calculator.calculate_properties("CCO"))
    assert "RDKit 计算描述符" in report
    descriptors, screening = report.split("### 💊 启发式筛选", 1)
    assert "≤ 500" not in descriptors and "≤ 140" not in descriptors
    assert "Lipinski" in screening and "Veber" in screening
    assert "理想" not in report and "优秀" not in report


def test_empty_properties_are_not_reported_as_complete_compliance(calculator):
    for text in prose_surfaces(calculator, {}):
        assert_bounded(text)
        assert "已评估 0/4 项" in text and "已评估 0/2 项" in text
        assert "不能判定全部符合" in text


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "N/A", True])
def test_unusable_rule_input_does_not_count_as_assessed(calculator, value):
    props = boundary_props(logp=value)
    for text in prose_surfaces(calculator, props):
        assert "已评估 3/4 项" in text
        assert "不完整" in text
        assert "不能判定全部符合" in text
