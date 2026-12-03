"""Homepage read-only predictions bind the model's choice to the original user request."""
import pytest

from src.agent.scientific_session.web_requirements import prepare_web_requirements
from src.web.decision_request import DecisionAdmissionError
from src.web.web_request import prepare_web_request


@pytest.mark.parametrize('tool,query,structures', [
    ('admet_predictor', 'CCO 和 CCN 哪个能进脑？', ['CCO', 'CCN']),
    ('admet_predictor', '帮我看看 CCO 的吸收、代谢和毒性。', ['CCO']),
    ('activity_predictor', 'CCO 和 CCN 在人源 BuChE 上表现怎么样？请给出 pIC50。', ['CCO', 'CCN']),
    ('activity_predictor', 'CCO 在人源 BuChE 上表现怎么样？Use the default model.', ['CCO']),
    ('activity_predictor', 'CCO 在丁酰胆碱酯酶（BuChE）上表现怎么样？', ['CCO']),
    ('reverse_target_predictor', 'CCO 的潜在作用对象有哪些？', ['CCO']),
])
def test_choice_compiles_one_original_prediction_and_survives_rebuilding(tool, query, structures):
    prepared = prepare_web_request({'message': query}, session_id='owner', trace_id='trace',
                                   prediction_tool=tool, prediction_smiles=tuple(structures))
    (step,) = prepared.requirements.steps
    assert prepared.required_tools == prepared.allowed_tools == {tool}
    assert step.tool_name == tool and step.required
    assert prepared.context.query == query
    if tool == 'activity_predictor':
        assert list(step.input_data['smiles']) == structures and step.input_data['query'] == query
    else:
        assert step.input_data.splitlines() == structures
    assert prepare_web_requirements(prepared.requirements, context=prepared.context,
        request_kind='scientific', allowed_tools={tool}, required_tools={tool}) == prepared.requirements


@pytest.mark.parametrize('tool,query,structures,options', [
    ('admet_predictor', 'CCO 能否进脑？', ['CCO'], {'enable_tools': False}),
    ('admet_predictor', '能否进脑？', ['CCO'], {}),
    ('admet_predictor', 'CCO 和 CCN 哪个能进脑？', ['CCN', 'CCO'], {}),
    ('admet_predictor', 'CCO 和 CCN 哪个能进脑？', ['CCO'], {}),
    ('admet_predictor', 'CCO 能否进脑？并查询文献。', ['CCO'], {}),
    ('admet_predictor', 'CCO 能否进脑？请保存结果。', ['CCO'], {}),
    ('activity_predictor', 'CCO 的效果怎样？', ['CCO'], {}),
    ('activity_predictor', 'CCO 在 EGFR 和 PDE4 上表现怎么样？', ['CCO'], {}),
    ('activity_predictor', 'CCO 在 PDE4 和 PDE5 上表现怎么样？', ['CCO'], {}),
    ('activity_predictor', 'CCO 在 PDE4 上表现怎么样？靶点物种为未知物种。', ['CCO'], {}),
    ('reverse_target_predictor', 'CCO 和 CCN 的潜在作用对象有哪些？', ['CCO', 'CCN'], {}),
    ('reverse_target_predictor', '用 3D 药效团为 CCO 寻找作用对象。', ['CCO'], {}),
    ('molecular_docking', 'CCO 能否进脑？', ['CCO'], {}),
])
def test_choice_cannot_override_permission_subject_target_method_or_another_obligation(tool, query, structures, options):
    with pytest.raises(DecisionAdmissionError):
        prepare_web_request({'message': query, **options}, session_id='owner', trace_id='trace',
                            prediction_tool=tool, prediction_smiles=tuple(structures))


def test_web_frame_cannot_choose_a_prediction():
    with pytest.raises(DecisionAdmissionError):
        prepare_web_request({'message': 'CCO 能进脑吗？', 'prediction_tool': 'admet_predictor'},
                            session_id='owner', trace_id='trace')


@pytest.mark.parametrize('tool,query', [
    ('activity_predictor', 'CCO 在人源 BuChE 上表现怎么样？请用我的自定义模型。'),
    ('activity_predictor', '用我自己的分类器，CCO 在 BuChE 上表现怎么样？'),
    ('activity_predictor', 'CCO 在 BuChE 上表现怎么样？请用 Model-42 模型。'),
    ('activity_predictor', 'CCO 在兔源 BuChE 上表现怎么样？'),
    ('activity_predictor', 'CCO 在人源 BuChE 上表现怎么样？分类阈值为 0.8。'),
    ('activity_predictor', 'CCO 在人源 BuChE 上表现怎么样？请记录到实验日志。'),
    ('reverse_target_predictor', 'CCO 的潜在作用对象有哪些？只看小鼠。'),
    ('reverse_target_predictor', 'CCO 的潜在作用对象有哪些？请只要相似度大于 0.8 的。'),
    ('reverse_target_predictor', 'CCO 的潜在作用对象有哪些？请只用 MACCS 指纹。'),
    ('reverse_target_predictor', 'CCO 的潜在作用对象有哪些？Use the MACCS fingerprint.'),
    ('reverse_target_predictor', 'CCO 的潜在作用对象有哪些？把弱匹配排在前面。'),
    ('admet_predictor', 'CCO 能否进脑？根据小鼠专用模型。'),
    ('admet_predictor', 'CCO 能不能穿过血脑屏障？以 0.9 作为概率阈值。'),
    ('admet_predictor', 'CCO 能不能穿过血脑屏障？给实验组发一份结果。'),
    ('admet_predictor', 'CCO 能不能穿过血脑屏障？随后导出为表格。'),
])
def test_unbound_prediction_controls_or_writes_never_start_a_partial_default(tool, query):
    with pytest.raises(DecisionAdmissionError) as exc:
        prepare_web_request({'message': query}, session_id='owner', trace_id='trace',
                            prediction_tool=tool, prediction_smiles=('CCO',))
    assert exc.value.code == 'prediction_options_clarification_required'


def test_explicit_reverse_route_cannot_drop_species_filter():
    with pytest.raises(DecisionAdmissionError) as exc:
        prepare_web_request({'message': 'CCO 在小鼠中可能作用于哪些蛋白？'},
                            session_id='owner', trace_id='trace')
    assert exc.value.code == 'prediction_options_clarification_required'
