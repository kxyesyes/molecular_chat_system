import asyncio
import json
from types import SimpleNamespace

import pytest

from src.system.model_lifecycle import ModelRequestGate
from tests.agent.test_docking_chat_controller import controller, frames, settle
from tests.agent.test_docking_control_feedback import runtime_sender
from tests.agent.test_docking_view_delivery import socket_for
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


@pytest.mark.parametrize("replacement", [
    "换一批。PDB 1CRN，配体 C、bad_smiles，先预检。",
    "换一批。请预检配体 C、bad_smiles 和受体白蛋白。",
])
def test_rejected_replacement_keeps_previous_report_read_only(tmp_path, monkeypatch, replacement):
    from src.web import docking_preflight

    calls = []
    policies = iter(["inspect", "explain", "previous_report", "require_all", "inspect", "inspect", "require_all",
                     "previous_report", "previous_report", "previous_report", "explain"])

    async def choose(_application, query, batch):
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

        async def explain(*_):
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
