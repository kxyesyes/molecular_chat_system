import asyncio
import json
from types import SimpleNamespace

import pytest

from src.system.model_lifecycle import ModelRequestGate
from tests.agent.test_docking_chat_controller import controller, frames, settle
from tests.agent.test_docking_control_feedback import runtime_sender
from tests.agent.test_docking_view_delivery import socket_for
from tests.agent.test_result_readback import ReadModel
from tests.agent.test_web_docking_coordinator import Rig


def test_hydrogen_bond_acceptor_descriptor_does_not_start_ligand_preflight():
    from src.web.docking_preflight import read_turn

    question = "比较 CCO 和 C，若氢键受体数至少为 1，只检查达标者的 Lipinski 规则。"
    assert read_turn(question, "owner", None, 100) is None
    assert read_turn("对受体 6SAM 先预检 CCO 和 C。", "owner", None, 100).inputs == ("CCO", "C")


@pytest.mark.parametrize('question', [
    '以 6SAM 为背景，配体 CCO、CCN，哪个分子的极性更高？',
    '把配体 CCO 和 CCN 的分子量告诉我，不要做分子对接',
])
def test_ligand_list_validation_cannot_replace_batch_for_an_unrelated_goal(tmp_path, question):
    from src.web.docking_preflight import LigandPreflight

    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        old = LigandPreflight(sender.websocket.scope['agent_session_id'], '1CRN', ('CO', 'CCC'))
        old.rows = [(i, raw, {'ok': True}) for i, raw in enumerate(old.inputs, 1)]
        sender._ligand_preflight = old
        seen = []

        async def classify(prompt, **_):
            seen.append(json.loads(prompt.split('\n')[-1]))
            return 'other'

        runtime.application.model = SimpleNamespace(generate=classify)
        runtime.application.model_request_gate = ModelRequestGate()
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            assert not await c.handle(sender, {'message': question})
            assert seen[0]['question'] == question and seen[0]['input_error']
            assert sender._ligand_preflight is old
            assert not frames(sender.websocket) and not rig.calls and not c.coordinator._roots
    asyncio.run(run())


@pytest.mark.parametrize("items,ordinal", [
    ("bad_smiles、CCO、CCN", 1), ("CCO、bad_smiles、CCN", 2), ("CCO、CCN、bad_smiles", 3),
    ("未知，CCO，CCN", 1), ("CCO，CCN，未知", 3), ("bad_smiles、bad_smiles_2", 1),
    ("CCO，CCN，先导化合物A", 3), ("CCO, CCN, check.smi", 3),
])
def test_preflight_rejects_incomplete_ligand_list(items, ordinal):
    from src.web.docking_preflight import read_turn

    previous = read_turn("PDB 6SAM，配体 CCO、CCN，先预检。", "owner", None, 100)
    with pytest.raises(ValueError, match=f"第 {ordinal} 项"):
        read_turn(f"PDB 6SAM，配体 {items}，全部都要通过预检。", "owner", previous, 100)


def test_explicit_single_docking_replaces_previous_preflight(tmp_path, monkeypatch):
    from src.web.docking_preflight import read_turn

    async def run():
        query = "用配体 CCC 与 PDB 6SAM 进行分子对接。"
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        sender._ligand_preflight = read_turn("PDB 6SAM，配体 CCO、CCN，先预检。",
            sender.websocket.scope["agent_session_id"], None, 100)
        runtime.application.model = object()
        received = []
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            async def begin(sender, attachment, text, history, structure, **kwargs):
                received.append((text, kwargs))
            monkeypatch.setattr(c, "_begin", begin)
            assert await c.handle(sender, {"message": query})
            await settle(runtime)
            assert received == [(query, {})]
            assert sender._ligand_preflight is None
    asyncio.run(run())


@pytest.mark.parametrize('query', [
    '用 CCO 与 PDB 6SAM 进行分子对接。',
    '把 CCO 和 CCN 分别与 PDB 6SAM 对接。',
    '用一段示例说明为什么选择 PDB 6SAM 和配体 CCO 进行分子对接。',
])
def test_a_closed_text_shape_does_not_own_the_turn_until_its_goal_is_reviewed(tmp_path, query):
    from src.web.docking_preflight import LigandPreflight
    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.full_web = True
        old = LigandPreflight(sender.websocket.scope['agent_session_id'], '1CRN', ('CO', 'CCC'))
        sender._ligand_preflight = old
        reviews = []

        async def classify(prompt, **opts):
            reviews.append(json.loads(prompt.split('\n')[-1]))
            return 'other'

        runtime.application.model = SimpleNamespace(generate=classify)
        runtime.application.model_request_gate = ModelRequestGate()
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            assert not await c.handle(sender, {'message': query})
            assert len(reviews) == 1 and reviews[0]['question'] == query
            assert sender._ligand_preflight is old and not rig.calls and not frames(sender.websocket)
    asyncio.run(run())


def test_reviewed_explicit_docking_only_enters_its_existing_confirmation_path(tmp_path, monkeypatch):
    query = '把 CCO 和 CCN 分别与 PDB 6SAM 对接。'
    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.full_web = True
        reviews, offered = [], []
        async def classify(prompt, **_):
            reviews.append(json.loads(prompt.split('\n')[-1]))
            return 'require_all'
        async def begin(_sender, _attachment, text, _history, _structure, **options):
            offered.append((text, options['batch']))
        runtime.application.model = SimpleNamespace(generate=classify)
        runtime.application.model_request_gate = ModelRequestGate()
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            monkeypatch.setattr(c, '_begin', begin)
            assert await c.handle(sender, {'message': query})
            await settle(runtime)
            assert len(reviews) == 1 and reviews[0]['direct'] and reviews[0]['question'] == query
            assert offered == [(query, {'pdb_id': '6SAM', 'ligands': [
                {'ordinal': 1, 'smiles': 'CCO'}, {'ordinal': 2, 'smiles': 'CCN'}]})]
            assert not rig.calls and not c.coordinator._roots
    asyncio.run(run())


def test_quoted_ligands_keep_their_original_rows_and_cannot_authorize_docking():
    from src.web.docking_preflight import bind_ligand_note

    query = '6SAM 的配体清单：CCO、CCN；麻烦看看能否得到能用的三维构象。'
    note = '麻烦看看能否得到能用的三维构象'
    batch = bind_ligand_note(query, 'CCO、CCN', note, 'owner', None, 3)
    assert (batch.inputs, batch.pdb) == (('CCO', 'CCN'), '6SAM')
    replaced = bind_ligand_note(query.replace('6SAM 的', '上次的受体是 6SAM。这次的'),
                                'CCO、CCN', note, 'owner', batch, 3)
    assert not replaced.pdb and replaced.inputs == batch.inputs
    with pytest.raises(ValueError, match='第 2 项'):
        bind_ligand_note(query.replace('CCN', 'bad_smiles、CCN'), 'CCO、bad_smiles、CCN',
                         note, 'owner', None, 3)
    for bad_query, quoted, alleged_note in [
        (query, 'CCN、CCO', note),
        (query.replace('CCN；', 'CCN、bad_smiles；'), 'CCO、CCN', 'bad_smiles；' + note),
        (query.replace('；' + note, '，先导化合物A'), 'CCO、CCN', '先导化合物A'),
        (query.replace('；' + note, '，check.smi'), 'CCO、CCN', 'check.smi'),
    ]:
        with pytest.raises(ValueError):
            bind_ligand_note(bad_query, quoted, alleged_note, 'owner', None, 3)


@pytest.mark.parametrize("text", [
    "请预检配体 CCO、CCN，与 PDB 6SAM 对接。",
    "请预检配体 CCO、CCN，与受体 PDB 6SAM 对接。",
    "Preflight ligands CCO and CCN against PDB 6SAM.",
    "Preflight ligands CCO and CCN against PDB 6SAM ; please check.",
])
def test_preflight_accepts_receptor_after_complete_list(text):
    from src.web.docking_preflight import read_turn

    batch = read_turn(text, "owner", None, 100)
    assert (batch.inputs, batch.pdb) == (("CCO", "CCN"), "6SAM")


@pytest.mark.parametrize('text', [
    '请将配体 CCO 与 BuChE 进行分子对接，给我结合能。',
    '请将配体 CCN 和受体白蛋白进行对接，给我结合能。',
    '用配体 CCN 与白蛋白对接，给我报告。',
    'Dock ligand CCO against albumin, report the binding energy.',
    'Dock ligand CCN with albumin and report the result.',
])
def test_single_ligand_and_named_receptor_do_not_claim_a_preflight_batch(text):
    from src.web.docking_preflight import read_turn

    previous = read_turn('PDB 6SAM，配体 CO、CCC，先预检。', 'owner', None, 100)
    assert read_turn(text, 'owner', None, 100) is None
    assert read_turn(text, 'owner', previous, 100) is None


def test_preflight_separates_trailing_instructions_from_ligands():
    from src.web.docking_preflight import read_turn

    query = "PDB 6SAM，配体 CCO、CCN，先预检，暂时别开始。"
    batch = read_turn(query, "owner", None, 100)
    assert (batch.inputs, batch.pdb) == (("CCO", "CCN"), "6SAM")
    with pytest.raises(ValueError, match="第 2 项"):
        read_turn(query.replace("CCN", "bad_smiles、CCN"), "owner", batch, 100)
    for label in ('先导化合物', '先导化合物A', 'check.smi'):
        with pytest.raises(ValueError, match="第 3 项"):
            read_turn(f'PDB 6SAM，配体 CCO、CCN，{label}。', "owner", batch, 100)


@pytest.mark.parametrize('plain_first,quote_punctuation', [(False,False),(False,True),(True,False)])
def test_source_bound_novel_note_only_inspects_and_keeps_the_old_report(tmp_path, monkeypatch, plain_first, quote_punctuation):
    from src.web import docking_preflight

    query = '6SAM 的配体清单：CCO、CCN；麻烦看看能否得到能用的三维构象。'
    note = '麻烦看看能否得到能用的三维构象'
    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        old = docking_preflight.LigandPreflight(sender.websocket.scope['agent_session_id'], '1CRN', ('N', 'CO'))
        old.rows = [(1, 'N', {'ok': True}), (2, 'CO', {'ok': True})]
        sender._ligand_preflight = old
        reviews, checks = [], []
        async def classify(prompt, **_):
            reviews.append(json.loads(prompt.split('\n')[-1])['question'])
            if plain_first and len(reviews) == 1:
                return 'inspect'
            return json.dumps(dict(policy='inspect', ligands='CCO、CCN', note=note + ('。' if quote_punctuation else '')))
        async def inspect(batch, live):
            assert live()
            checks.append(batch.inputs)
            batch.rows = [(i, raw, {'ok': True}) for i, raw in enumerate(batch.inputs, 1)]
        runtime.application.model = SimpleNamespace(generate=classify)
        runtime.application.model_request_gate = ModelRequestGate()
        monkeypatch.setattr(docking_preflight, 'check_ligands', inspect)
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            assert await c.handle(sender, {'message': query})
            await settle(runtime)
            report = frames(sender.websocket)[-1]['content']
            assert '候选 1 · CCO · 通过' in report and '候选 2 · CCN · 通过' in report
            assert reviews == [query] * (2 if plain_first else 1) and checks == [('CCO', 'CCN')]
            assert sender._ligand_preflight.previous_report.pdb == '1CRN'
            assert not rig.calls and not c.coordinator._roots
    asyncio.run(run())


def test_inspection_span_repair_cannot_change_to_a_docking_action():
    from src.web.docking_preflight import LigandPreflight, choose_policy
    answers = iter(['inspect', 'require_all'])

    async def generate(*args, **kwargs):
        return next(answers)

    app = SimpleNamespace(model=SimpleNamespace(generate=generate), model_request_gate=ModelRequestGate())
    original = LigandPreflight('owner', '', (), input_error='第 3 项需要核对。')
    query = '6SAM 的配体清单：CCO、CCN；能生成构象吗？'
    assert asyncio.run(choose_policy(app, query, original)) == 'inspect'


def test_unavailable_model_never_starts_a_preparation(tmp_path):
    async def unavailable(*args, **kwargs):
        raise ConnectionError("private provider diagnostic")
    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.application.model_request_gate = ModelRequestGate()
        runtime.application.model = SimpleNamespace(generate=unavailable)
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            assert await c.handle(sender, {"message": "预检两个配体 CCO 和 CCN。"})
            await settle(runtime)
            result = next(f for f in frames(sender.websocket) if f["type"] == "agent_result")
            assert result["status"] == "failed"
            assert "请重试" in result["display_answer"] and "diagnostic" not in str(result)
            assert not sender._ligand_preflight.rows and not c.coordinator._roots
            assert not sender._ligand_preflight.inputs and sender._ligand_preflight.input_error
    asyncio.run(run())


@pytest.mark.parametrize("question", [
    "刚刚这批配体中，哪些通过了预检？只解释，不要运行对接。",
    "这批配体里哪些通过了预检，只解释一下。",
    "上一批配体，哪些通过了预检？",
    "这批配体，哪些通过了预检？",
])
def test_current_batch_question_is_not_a_replacement_list(question):
    from src.web.docking_preflight import read_turn

    previous = read_turn("PDB 6SAM，配体 CO、CCC，先预检。", "owner", None, 100)
    assert read_turn(question, "owner", previous, 100) is previous
    assert read_turn(question, "another-owner", previous, 100) is None


@pytest.mark.parametrize("query,reply,error", [
    ("把第 3、1 项拿去对接。", None, None),
    ("选第 3、1 项。", None, None),
    ("选第 3、1 项，对接。", None, None),
    ("把本批预检的第 3、1 项与 PDB 6SAM 对接。", None, None),
    ("把候选 3 和 1 都与 PDB 6SAM 对接。", "预检那份", None),
    ("把候选 3 和 1 都与 PDB 6SAM 对接。", "生成卡片那份", None),
    ("把候选 #3 和候选 #1 都与 PDB 6SAM 对接。", "预检那份", None),
    ("把候选 3、1 与 PDB 6SAM 对接。", "unselected:预检那份", None),
    ("把候选 3、1 与 PDB 6SAM 对接。", "unselected:生成卡片那份", "选择"),
    ("把候选 3 和 1 与刚才的受体对接。", "预检那份", "PDB"),
    ("把候选 3 和 1 与 PDB 6SAM 对接。", "changed cards", "重新"),
    ("把候选 3 和 1 与 PDB 6SAM 对接。", "replaced batch", None),
    ("把候选 3 和 1 与 PDB 1CRN 对接。", "预检那份", "6SAM"),
    ("把候选 3、1、2 与 PDB 6SAM 对接。", "生成卡片那份", "最多"),
    ("把第 1、1 项拿去对接。", None, "重复"),
    ("把第 4、1 项拿去对接。", None, "没有候选 4"),
])
def test_dock_verified_ordinals_from_named_list(tmp_path, monkeypatch, query, reply, error):
    from src.web import docking_preflight
    from src.web.scientific_references import ScientificReferenceService
    from tests.agent.test_scientific_reference_web import pointer, seed

    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for("owner"))
        runtime.application.model = object()
        runtime.references = ScientificReferenceService(rig.state)
        extra = {}
        if reply and reply.startswith("unselected:"):
            extra["unselected_candidate_collections"] = True
        elif reply:
            event, = runtime.references.project(seed(rig.state, (("CO", "CCC", "O"),)), session_id="owner")
            assert runtime.references.confirm(event["reference"], session_id="owner")
            extra["reference"] = pointer(event)

        checked = []
        prepared = []
        async def inspect(*args, direct=False):
            assert not direct
            return "inspect"
        async def check(batch, live):
            assert live()
            batch.rows = [(i, smi, {"ok": True, "canonical_smiles": smi, "sdf_bytes": smi.encode()})
                          for i, smi in enumerate(batch.inputs, 1)]
            checked.append(batch.rows)
        async def begin(*args, **kwargs):
            prepared.append(kwargs)
            return True
        monkeypatch.setattr(docking_preflight, "choose_policy", inspect)
        monkeypatch.setattr(docking_preflight, "check_ligands", check)

        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            monkeypatch.setattr(c, "_begin", begin)
            async def send(message):
                assert await c.handle(sender, {"message": message, **extra})
                await settle(runtime)
            await send("PDB 6SAM，配体 CCO、CCN、C，先检查能不能用。")
            assert len(checked) == 1
            await send(query)
            if reply:
                last = frames(sender.websocket)[-1]
                answer = last.get("content") or last["message"]
                assert "预检" in answer and "生成" in answer
                assert not prepared and not rig.calls and not c.coordinator._roots
                if reply == "changed cards":
                    extra.clear()
                    reply_text = "生成卡片那份"
                else:
                    reply_text = reply.removeprefix("unselected:")
                if reply == "replaced batch":
                    await send("换一批，PDB 6SAM，配体 C、CC，先预检。")
                    assert not await c.handle(sender, {"message": "预检那份", **extra})
                    assert sender._ligand_preflight.inputs == ("C", "CC") and not prepared
                    return
                if error == "最多":
                    monkeypatch.setenv("MEDCHAT_DOCKING_MAX_BATCH_LIGANDS", "2")
                await send(reply_text)
            if error:
                assert error in frames(sender.websocket)[-1]["content"] and not prepared
                assert sender._ligand_preflight.inputs == ("CCO", "CCN", "C")
                return
            result, = prepared
            ligands = result["batch"]["ligands"]
            assert result["batch"]["pdb_id"] == "6SAM"
            expected = ["O", "CO"] if reply == "生成卡片那份" else ["C", "CCO"]
            assert [(row["ordinal"], row["smiles"]) for row in ligands] == list(zip([3, 1], expected))
            if reply != "生成卡片那份":
                assert result["prepared"] == {3: checked[0][2][2], 1: checked[0][0][2]}
            assert len(checked) == 1
    asyncio.run(run())


@pytest.mark.parametrize("query", [
    "如果选第 3、1 项会怎样？", "选第 3、1 项，暂时不对接。", "不要把候选 3 和 1 与 PDB 6SAM 对接。",
])
def test_question_or_negation_does_not_select_preflight_rows(query):
    from src.web.docking_batch_request import read_preflight_selection
    from src.web.docking_preflight import LigandPreflight

    current = LigandPreflight("owner", "6SAM", ("C", "O"), rows=[(1, "C", {"ok": True})])
    assert read_preflight_selection(query, current, None) is None


@pytest.mark.parametrize("query", [
    "比较配体 CCO、CCN 的 logP。",
    "请检查配体 CCO 和 CCN 的 logP。",
    "PDB 6SAM，检查配体 CCO、CCN 的分子量。",
    "PDB 6SAM，计算配体 CCO、CCN 的溶解度。",
    "请比较配体 CCO、CCN 的对接分数。",
    "Compare ligands CCO and CCN for logP with PDB 6SAM.",
])
def test_new_list_with_cards_does_not_steal_a_property_question(query):
    from src.web.docking_preflight import read_turn

    assert read_turn(query, "owner", None, 100, allow_followup=False) is None


def test_unselected_collections_signal_is_only_a_boolean_chat_hint():
    import json
    from src.web.decision_request import DecisionAdmissionError, validate_request_envelope
    from src.web.legacy_websocket_protocol import LegacyFrameError, decode_legacy_frame

    payload = {"type": "chat", "message": "选第 3、1 项。", "unselected_candidate_collections": True}
    identity = dict(session_id="owner", trace_id="test")
    assert validate_request_envelope(payload, **identity).reference is None
    assert decode_legacy_frame(json.dumps(payload))["unselected_candidate_collections"] is True
    payload["unselected_candidate_collections"] = {"presentation_id": "not-a-reference"}
    with pytest.raises(DecisionAdmissionError):
        validate_request_envelope(payload, **identity)
    with pytest.raises(LegacyFrameError):
        decode_legacy_frame(json.dumps(payload))


@pytest.mark.parametrize("replacement", [
    "换一批。PDB 1CRN，配体 C、bad_smiles，先预检。",
    "换一批。请预检配体 C、bad_smiles 和受体白蛋白。",
])
def test_rejected_replacement_keeps_previous_report_read_only(tmp_path, monkeypatch, replacement):
    from src.web import docking_preflight

    calls = []
    policies = iter(["inspect", "explain", "previous_report", "require_all", "inspect", "inspect", "require_all",
                     "previous_report", "previous_report", "previous_report", "explain"])

    async def choose(_application, query, batch, **_):
        if query == replacement:
            assert batch.input_error
            return "inspect"
        return next(policies)

    async def check(batch, live):
        assert live()
        calls.append(batch.inputs)
        batch.rows = [(i, raw, {"ok": True, "canonical_smiles": raw})
                      for i, raw in enumerate(batch.inputs, 1)]

    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.application.model = object()
        monkeypatch.setattr(docking_preflight, "choose_policy", choose)
        monkeypatch.setattr(docking_preflight, "check_ligands", check)
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            async def turn(query):
                offset = len(frames(sender.websocket))
                assert await c.handle(sender, {"message": query})
                await settle(runtime)
                last = frames(sender.websocket)[offset:][-1]
                return last.get("content") or last["message"]
            assert "CO · 通过" in await turn("PDB 6SAM，配体 CO、CCC，先预检。")
            assert "第 2 项" in await turn(replacement)
            answer = await turn("刚换的这批，哪些通过了预检？")
            assert "第 2 项" in answer and "CCC" not in answer
            old = await turn("上一批配体，哪些通过了预检？")
            assert "上一批" in old and "6SAM" in old and "候选 2 · CCC · 通过" in old
            assert "第 2 项" in await turn("把这批都拿去对接。")
            assert not rig.calls and not c.coordinator._roots
            for _ in range(2):
                assert "候选 2 · CC · 通过" in await turn("换掉上一批的 6SAM。请预检配体 C、CC 和受体白蛋白。")
                assert sender._ligand_preflight.pdb == ""
            missing_pdb = await turn("把这批都拿去对接。")
            assert "补充" in missing_pdb and "PDB" in missing_pdb
            assert sender._ligand_preflight.pdb == "" and not rig.calls and not c.coordinator._roots
            assert await turn("请回顾上一批 PDB 6SAM 的预检结果。") == old
            missing = await turn("请回顾上一批 PDB 2XYZ 的预检结果。")
            assert "没有" in missing and "CCC" not in missing
            assert await turn("请回顾上一批的预检结果：PDB 6SAM，配体 CO、CCC。") == old
            new = await turn("这批用 PDB 1CRN，哪些通过了预检？")
            assert "候选 2 · CC · 通过" in new and "CCC" not in new
            assert sender._ligand_preflight.pdb == "1CRN"
            assert calls == [("CO", "CCC"), ("C", "CC")]
    asyncio.run(run())


def test_new_batch_is_admitted_when_preflight_complete_is_sent(tmp_path, monkeypatch):
    from src.web import docking_preflight

    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.application.model = object()
        delivered = {kind: asyncio.Event() for kind in ("agent_result", "complete")}
        release = {kind: asyncio.Event() for kind in delivered}
        send = sender.send_text

        async def hold_after_send(*args, **kwargs):
            await send(*args, **kwargs)
            kind = frames(sender.websocket)[-1]["type"]
            if kind in delivered:
                delivered[kind].set()
                await release[kind].wait()

        async def explain(*_, **options):
            return "explain"

        monkeypatch.setattr(sender, "send_text", hold_after_send)
        monkeypatch.setattr(docking_preflight, "choose_policy", explain)
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            socket_send = sender.websocket.send_text

            async def check_physical_send(text):
                if json.loads(text)["type"] == "complete":
                    assert c.busy(sender)
                await socket_send(text)

            monkeypatch.setattr(sender.websocket, "send_text", check_physical_send)
            replacement = {"message": "换一批。PDB 6SAM，配体 C、bad_smiles，先预检。"}
            try:
                assert await c.handle(sender, {"message": "哪些通过了预检？PDB 1CRN，配体 CO、CCC。"})
                await asyncio.wait_for(delivered["agent_result"].wait(), 2)
                report_task = sender._chat_docking.work
                assert c.busy(sender)
                assert await c.handle(sender, replacement)
                assert frames(sender.websocket)[-1]["code"] == "docking_in_progress"

                release["agent_result"].set()
                await asyncio.wait_for(delivered["complete"].wait(), 2)
                assert await c.handle(sender, replacement)
                error = frames(sender.websocket)[-1]
                assert error["code"] == "docking_unavailable"
                assert error["docking_batch_clarification"] and "第 2 项" in error["message"]
                assert sender._ligand_preflight.input_error == error["message"]
                assert not c.busy(sender)
                assert report_task in runtime.tasks and not report_task.done()
                assert not rig.calls and not c.coordinator._roots
            finally:
                for gate in release.values():
                    gate.set()
                await settle(runtime)

    asyncio.run(run())


def test_preflight_followups_reuse_actual_rows_and_only_offer_requested_subset(tmp_path, monkeypatch):
    from src.docking import chat_preparation

    caffeine = "Cn1c(=O)c2c(ncn2C)n(C)c1=O"
    policies = iter(["inspect", "explain", "compare_history", "other", "require_all", "use_passed"])
    calls, confirmations = [], []

    async def generate(prompt, **kwargs):
        assert "6SAM" in prompt
        return next(policies)

    async def prepare(operation, *, inputs, deadline, owner):
        assert operation == "ligand"
        calls.append(inputs["smiles"])
        return chat_preparation.build_ligand_sdf(inputs["smiles"])

    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.application.model = SimpleNamespace(generate=generate)
        runtime.application.model_request_gate = ModelRequestGate()
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            async def begin(sender, attachment, query, history, structure, **kwargs):
                confirmations.append(kwargs)
            async def show(*args):
                pass
            monkeypatch.setattr(c, "_begin", begin)
            monkeypatch.setattr(c, "_show", show)
            monkeypatch.setattr(chat_preparation, "run_preparation", prepare)
            for message in [f"PDB 6SAM，配体 CCO、{caffeine}、CCN，先检查能不能用。",
                            "第二个卡在哪里？", "上次可以，是什么变了？", "今天聊点别的",
                            "得全部能做才继续。", "改主意了，可以用的就先做。"]:
                if message == "今天聊点别的":
                    assert not await c.handle(sender, {"message": message})
                    continue
                assert await c.handle(sender, {"message": message})
                await settle(runtime)
            answers = [f["display_answer"] for f in frames(sender.websocket) if f["type"] == "agent_result"]
            assert len(answers) == 4 and "候选 2" in answers[1] and "结构" in answers[1]
            assert "缺少可核对的上次制备条件" in answers[2] and "整批已暂停" in answers[3]
            assert len(calls) == 3
            assert len(confirmations) == 1
            assert confirmations[0]["batch"]["ligands"] == [
                {"ordinal": 1, "smiles": "CCO"}, {"ordinal": 3, "smiles": "CCN"}]
            assert [r["ordinal"] for r in confirmations[0]["skipped"]] == [2]
            assert not rig.calls and not c.coordinator._roots
            await c.disconnect(sender)
            assert not await c.handle(sender, {"message": "第二个卡在哪里？"})
    asyncio.run(run())




@pytest.mark.parametrize('question, decision, expected, review', [
    ('这两个先列张确认单给我过目，CCO 和 CCN 与 PDB 6SAM。', {'policy':'require_all'}, 'form', 'require_all'),
    ('Please set up CCO and CCN against 6SAM for my review.', {'policy':'require_all'}, 'form', 'require_all'),
    ('6SAM 这个口袋，CCO、CCN 都安排一下，确认单先给我看看。', {'policy':'require_all'}, 'form', 'require_all'),
    ('CCO 和 CCN 与 6SAM 分别对接', {'policy':'require_all'}, 'form', 'require_all'),
    ('CCO 和 CCN 与 6SAM 先别对接', {'policy':'require_all'}, 'stop', 'hold'),
    ('CCO 和 CCN 与 6SAM 不对接', {'policy':'require_all'}, 'stop', 'hold'),
    ('CCO 和 CCN 与 6SAM，跳过没通过的继续。', {'policy':'use_passed'}, 'form', 'use_passed'),
    ('CCO 和 CCN 与 6SAM，跳过没通过的，但先别对接。', {'policy':'use_passed'}, 'stop', 'hold'),
    ('把 CCO 和 CCN 分别对接', {'policy':'require_all'}, 'PDB', 'require_all'),
    ('把 CCO、CCN 与 6SAM 对接，同时加上 C。', {'policy':'require_all'}, 'stop', None),
    ('把 CCO 和 CCN 与 6SAM 对接吗？', {'policy':'other'}, 'other', None),
    ('把 CCO 和 CCN 与 6SAM 对接并预测活性', {'policy':'other'}, 'other', None),
    ('不要把 CCO 和 CCN 与 6SAM 对接', {'policy':'require_all'}, 'stop', 'hold'),
    ('把 CCO 和 CCN 与 6SAM 对接并预测活性', {'policy':'require_all'}, 'stop', 'hold'),
    ('把 CCO 和 CCN 与 6SAM 对接', {'policy':'require_all', 'ligands':['C']}, 'stop', None),
    ('把 CCO 和 CCN 与 6SAM 对接', {'policy':'require_all', 'pdb':'1CRN'}, 'stop', None),
    ('把 CCO 和 CCN garbage 与 6SAM 对接', {'policy':'require_all'}, '第 2 项', None),
    ('把 CCO 和 bad_smiles 和 CCN 与 6SAM 对接', {'policy':'require_all'}, '第 2 项', None),
    ('把 CCO 和 CCN 与 6SAM 对接，再与 1CRN 对接', {'policy':'require_all'}, 'stop', None),
    ('把 CCO 和 CCN 与 6SAM 对接，先预检，暂时别开始', {'policy':'inspect'}, 'inspect', None),
])
def test_pi_owns_batch_intent_but_never_the_operands(tmp_path, monkeypatch, question, decision, expected, review):
    from src.web import docking_preflight

    async def run():
        rig = Rig(tmp_path)
        runtime, sender = runtime_sender(socket_for())
        runtime.full_web = True
        confirmations = [] if review is None else [
            {} if review == 'hold' else dict(form=review, source='supplied')]
        if expected == 'inspect':
            confirmations.append(dict(inspect='supplied', positions=[1, 2]))
        model = runtime.application.model = ReadModel(decision, *confirmations)
        runtime.application.model_request_gate = ModelRequestGate()
        forms, checks = [], []

        async def check(batch, live):
            assert live()
            checks.append(batch.inputs)
            batch.rows = [(i, raw, {'ok': True, 'canonical_smiles': raw})
                          for i, raw in enumerate(batch.inputs, 1)]

        async def capture(*args, **kwargs):
            forms.append(kwargs['batch'])

        monkeypatch.setattr(docking_preflight, 'check_ligands', check)
        async with rig.client() as client:
            c = controller(runtime, rig.coordinator(client), enabled=True)
            monkeypatch.setattr(c, '_begin', capture)
            assert await c.handle(sender, {'message': question}) is (expected != 'other')
            await settle(runtime)
            assert len(model.calls) == 1 + len(confirmations)
            for request in model.calls:
                assert json.loads(request[-1]['content'])['question'] == question
            if expected == 'inspect':
                assert json.loads(model.calls[-1][-1]['content']) == dict(question=question, pdb='6SAM',
                    entries=[dict(position=1, smiles='CCO'), dict(position=2, smiles='CCN')])
            elif confirmations:
                assert set(json.loads(model.calls[-1][-1]['content'])) == {'question', 'ligands', 'pdb', 'checked'}
            if expected == 'form':
                assert forms == [dict(pdb_id='6SAM', ligands=[
                    dict(ordinal=1, smiles='CCO'), dict(ordinal=2, smiles='CCN')])]
            else:
                assert not forms
                assert checks == ([('CCO', 'CCN')] if expected == 'inspect' else [])
                if expected == 'PDB':
                    assert 'PDB' in frames(sender.websocket)[-1]['content']
                if expected.startswith('第'):
                    assert expected in frames(sender.websocket)[-1]['message']
            assert not rig.calls and not c.coordinator._roots

    asyncio.run(run())
