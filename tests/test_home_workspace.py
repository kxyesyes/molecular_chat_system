from io import BytesIO
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.web.agent_session_config import setup_agent_sessions


def test_project_document_question_archive_and_owner_isolation(tmp_path, monkeypatch):
    from src.web.routes.workspace_routes import setup_workspace_routes
    monkeypatch.setenv("MEDCHAT_AGENT_SESSION_DB", str(tmp_path / "session.db"))
    prompts = []

    async def answer(prompt):
        prompts.append(prompt)
        return "终点是溶解度。"

    def build():
        app = FastAPI()
        setup_agent_sessions(app)
        setup_workspace_routes(app, tmp_path / "projects", answer)
        return TestClient(app, base_url="http://localhost")

    owner, stranger = build(), build()
    base = "/api/workspace"
    project = owner.post(base + "/projects", json={"name": "实验一"}).json()["id"]
    root = f"{base}/projects/{project}"
    assert owner.patch(root, json={"name": "资料组"}).status_code == 200
    doc = owner.post(root + "/documents", files={"file": ("研究.md", "终点是溶解度。".encode())}).json()["id"]
    path = f"{base}/documents/{doc}"
    assert owner.get(path).content == "终点是溶解度。".encode()
    assert stranger.get(path).status_code == 404
    assert stranger.post(path + "/questions", json={"question": "终点？"}).status_code == 404
    assert not prompts
    result = owner.post(path + "/questions", json={"question": "研究终点是什么？"})
    assert result.json()["answer"] == "终点是溶解度。"
    assert "研究终点是什么？" in prompts[0] and "终点是溶解度。" in prompts[0]
    reopened = build()
    reopened.cookies.update(owner.cookies)
    state = reopened.get(base + "/projects").json()
    assert any(p["name"] == "资料组" for p in state)
    detail = reopened.get(root).json()
    assert detail["documents"][0]["name"] == "研究.md"
    assert detail["questions"][0]["answer"] == result.json()["answer"]
    assert reopened.post(path + "/questions", json={"question":"它在文中出现了吗？"}).status_code == 200
    assert "研究终点是什么？" in prompts[-1]
    assert stranger.get(root).status_code == 404
    assert owner.post(root + "/documents", files={"file": ("空.txt", b"  ")}).status_code == 422
    assert owner.post(root + "/documents", files={"file": ("data.exe", b"word")}).status_code == 415
    assert owner.post(base + "/projects", json={"name":"  "}).status_code == 422
    assert owner.post(base + "/projects", json={"name":"资料组"}).status_code == 409


def test_same_named_uploads_keep_their_source_in_project_and_history(tmp_path, monkeypatch):
    from urllib.parse import unquote
    from src.web.routes.workspace_routes import setup_workspace_routes

    monkeypatch.setenv("MEDCHAT_AGENT_SESSION_DB", str(tmp_path / "sessions.db"))
    prompts = []
    async def answer(prompt):
        prompts.append(prompt)
        return "测试回答"

    app = FastAPI()
    setup_agent_sessions(app)
    setup_workspace_routes(app, tmp_path / "projects", answer)
    base = "/api/workspace"
    name = "测定记录 (复核).csv"
    with TestClient(app, base_url="http://localhost") as client:
        expected_history = {}
        for project_name, batches in [("组一", ["春季", "夏季"]), ("组二", ["秋季"])]:
            project = client.post(base + "/projects", json={"name": project_name}).json()["id"]
            root = f"{base}/projects/{project}"
            expected_docs = []
            for number, batch in enumerate(batches, 1):
                raw = ("批次\r\n" + batch + "\r\n").encode("utf-8-sig")
                doc = client.post(root + "/documents", files={"file": (name, raw)}).json()["id"]
                path = f"{base}/documents/{doc}"
                downloaded = client.get(path)
                assert downloaded.content == raw
                assert unquote(downloaded.headers["Content-Disposition"]).endswith(name)
                assert client.post(path + "/questions", json={"question": "哪一批？"}).is_success
                assert batch in prompts[-1]
                assert all(other not in prompts[-1] for other in ("春季", "夏季", "秋季") if other != batch)
                ordinal = number if len(batches) > 1 else None
                expected_docs.insert(0, (doc, name, ordinal))
                expected_history[doc] = (project_name, ordinal)
            detail = client.get(root).json()
            assert [(d["id"], d["name"], d["upload_number"]) for d in detail["documents"]] == expected_docs
            assert [(q["document_id"], q["name"], q["upload_number"]) for q in detail["questions"]] == expected_docs
        history = client.get(base + "/questions").json()
        assert {q["document_id"]: (q["project_name"], q["upload_number"]) for q in history} == expected_history


def test_archive_uses_verified_result_and_owner(tmp_path, monkeypatch):
    from src.agent.persistence.sqlite_store import SQLiteAgentStateStore
    from src.agent.persistence.result_details import publish_result_details
    from src.web.routes.workspace_routes import setup_workspace_routes
    from src.web.agent_session import COOKIE_NAME

    monkeypatch.setenv("MEDCHAT_AGENT_SESSION_DB", str(tmp_path / "sessions.db"))
    app = FastAPI()
    setup_agent_sessions(app)
    store = SQLiteAgentStateStore(tmp_path / "state" / "agent.sqlite")
    setup_workspace_routes(app, tmp_path / "projects", None, lambda: store)
    client, other = [TestClient(app, base_url="http://localhost") for _ in range(2)]
    base = "/api/workspace"
    project = client.post(base + "/projects", json={"name":"旧分析"}).json()["id"]
    different = other.post(base + "/projects", json={"name":"独立项目"}).json()["id"]
    owner = app.state.agent_session_store.resolve(client.cookies.get(COOKIE_NAME))
    trace = "a" * 32
    store.start_run({"trace_id":trace, "status":"completed", "user_id":owner,
                     "session_id":owner, "query":"已保存的分析"})
    data = {"format":"summary_details_v1", "trace_id":trace, "status":"completed",
            "tool_result_sequence":[], "display_redacted":False, "warnings":[], "error":None}
    reference = publish_result_details(store, trace, session_id=owner, payload=data)
    assert reference
    assert client.get(base + "/runs").json()[0]["title"] == "已保存的分析"
    assert other.get(base + "/runs").json() == []
    assert client.get(base + "/runs/" + trace + "/reference").json() == reference
    assert other.get(base + "/runs/" + trace + "/reference").status_code == 404
    body = {"kind":"run", "record":trace}
    assert other.post(f"{base}/projects/{different}/bookmarks", json=body).status_code == 404
    assert client.post(f"{base}/projects/{project}/bookmarks", json=body).status_code == 200
    assert client.get(f"{base}/projects/{project}").json()["bookmarks"][0]["title"] == "已保存的分析"


def test_docx_and_long_document_retrieval():
    from src.web.project_workspace import document_text, document_prompt
    buf = BytesIO()
    with ZipFile(buf, "w") as doc:
        doc.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>采样时间</w:t></w:r></w:p></w:document>')
    assert document_text("报告.docx", buf.getvalue()) == "采样时间"
    prompt = document_prompt("长文档", "a" * 18000 + "采样时间：下午三时", "采样时间是什么？")
    assert "[13] 采样时间：下午三时" in prompt
    assert len(prompt) < 13000


def test_long_document_prioritizes_current_topic_and_uses_history_for_ties():
    from src.web.project_workspace import document_prompt

    body = "采购预算审批编号".ljust(1500) * 8 + "签字人为林老师。"
    history = [{"question": "采购预算审批编号是什么？", "answer": "见采购段。"}]
    prompt = document_prompt("审批记录", body, "签字人是谁？", history)
    assert "[9] 签字人为林老师。" in prompt

    history = [{"question": "签字人是谁？", "answer": "见第九段。"}]
    follow_up = document_prompt("审批记录", body, "请再说明。", history)
    assert "[9] 签字人为林老师。" in follow_up


def test_document_paragraphs_and_bibliography_are_not_generated_source_labels():
    from src.web.project_workspace import document_prompt

    body = "处理条件\n样本名称\n原文第三段，详见参考文献 [34]。"
    assert body in document_prompt("记录", body, "请解释第 3 段提到的参考文献 [34]。")


def test_bibliography_followup_is_not_validated_as_a_source_passage():
    from src.web.project_workspace import document_prompt

    body = "方法引用参考文献 [34]，作者是陈老师。"
    history = [{"question": "该方法出自哪里？", "answer": "来源段 [1] 提到参考文献 [34]。"}]
    assert body in document_prompt("记录", body, "请解释文中引用的 [34]。")
    assert body in document_prompt("记录", body, "参考文献 [34] 是谁写的？", history)


def test_source_label_applies_to_each_bracket_in_a_list():
    from fastapi import HTTPException
    import pytest
    from src.web.project_workspace import document_prompt

    body = "".join(("签收人：" + name).ljust(1500, "。") for name in "甲乙丙丁戊己庚辛壬癸子丑")
    prompt = document_prompt("记录", body, "请对照来源段 [9] 和 [12]。")
    assert "[9] 签收人：壬" in prompt and "[12] 签收人：丑" in prompt
    recent = [{"question": "签收人呢？", "answer": "见来源段 [9] 至 [12]。"}]
    assert "[12] 签收人：丑" in document_prompt("记录", body, "再展开 [12]。", recent)
    with pytest.raises(HTTPException) as exc:
        document_prompt("记录", body, "请对照来源段 [9]、[12] 和 [13]。")
    assert exc.value.status_code == 422


def test_document_followup_binds_the_requested_source_passages(tmp_path, monkeypatch):
    from src.web.routes.workspace_routes import setup_workspace_routes

    monkeypatch.setenv("MEDCHAT_AGENT_SESSION_DB", str(tmp_path / "sessions.sqlite"))
    prompts = []

    async def answer(prompt):
        prompts.append(prompt)
        return "记录见 [12]。"

    app = FastAPI()
    setup_agent_sessions(app)
    setup_workspace_routes(app, tmp_path / "projects", answer)
    body = "".join(f"记录标记-{n:02d}。请展开刚才引用的那部分资料。".ljust(1500, "。")
                   for n in range(1, 12)) + "签收人为陆老师。"
    with TestClient(app, base_url="http://localhost") as client:
        base = "/api/workspace"
        project = client.post(base + "/projects", json={"name": "校对"}).json()["id"]
        doc = client.post(f"{base}/projects/{project}/documents",
                          files={"file": ("记录.txt", body.encode())}).json()["id"]
        path = f"{base}/documents/{doc}/questions"
        for question in ("签收人是谁？", "请展开刚才引用的 [12]。", "请对照第 3 段和第十二段。"):
            assert client.post(path, json={"question": question}).is_success
            assert "[12] 签收人为陆老师。" in prompts[-1]
        assert "[3] 记录标记-03" in prompts[-1]
        assert len(prompts[-1]) < 13_000
        records = client.get(base + "/questions").json()
        for question, hint in (("请展开来源段 [13]。", "12"), ("请对照第 2 至 12 段。", "8")):
            unavailable = client.post(path, json={"question": question})
            assert unavailable.status_code == 422 and hint in unavailable.json()["detail"]
        assert len(prompts) == 3 and client.get(base + "/questions").json() == records
        assert client.get(f"{base}/documents/{doc}").content == body.encode()


def test_configured_model_receives_source_and_provider_failure_is_retryable(tmp_path, monkeypatch):
    import json
    import httpx
    from src.system.openai_compatible_model import OpenAICompatibleModel
    from src.web.project_workspace import generate_document_answer
    from src.web.routes.workspace_routes import setup_workspace_routes
    monkeypatch.setenv("MEDCHAT_AGENT_SESSION_DB", str(tmp_path / "sessions.db"))
    calls = []

    def upstream(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"choices":[{"message":{"content":"室温 [1]"},"finish_reason":"stop"}]})

    model = OpenAICompatibleModel("fixture", "reading-model", "https://example.invalid/v1",
                                  client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    app = FastAPI()
    setup_agent_sessions(app)
    setup_workspace_routes(app, tmp_path / "projects",
                           lambda prompt: generate_document_answer(model, prompt))
    with TestClient(app, base_url="http://localhost") as client:
        base = "/api/workspace"
        p = client.post(base + "/projects", json={"name":"实验"}).json()["id"]
        d = client.post(f"{base}/projects/{p}/documents",files={"file":("资料.txt","样品保持室温。".encode())}).json()["id"]
        path = f"{base}/documents/{d}/questions"
        question = {"question":"样品温度？"}
        assert client.post(path, json=question).status_code == 503
        assert client.get(base + "/questions").json() == []
        assert client.post(path, json=question).json()["answer"] == "室温 [1]"
        assert all(call["model"] == "reading-model" and "tools" not in call for call in calls)
        assert "样品保持室温。" in calls[1]["messages"][0]["content"]


def test_task_bookmark_requires_same_owner(tmp_path, monkeypatch):
    from src.task_runtime import routes
    from src.task_runtime.manager import TaskManager
    from src.web.routes.workspace_routes import setup_workspace_routes
    from src.web.agent_session import COOKIE_NAME
    monkeypatch.setenv("MEDCHAT_AGENT_SESSION_DB", str(tmp_path / "sessions.db"))
    app = FastAPI()
    manager = TaskManager(tmp_path / "tasks.sqlite")
    monkeypatch.setattr(routes, "get_task_manager", lambda: manager)
    setup_agent_sessions(app)
    routes.setup_task_routes(app)
    setup_workspace_routes(app, tmp_path / "projects", None)
    base = "/api/workspace/projects"
    with TestClient(app, base_url="http://localhost") as a, TestClient(app, base_url="http://localhost") as b:
        pa, pb = [c.post(base, json={"name":"项目"}).json()["id"] for c in (a,b)]
        owner = app.state.agent_session_store.resolve(a.cookies.get(COOKIE_NAME))
        manager.store.create("t1","activity_prediction",{},owner_session_id=owner)
        body = {"kind":"task", "record":"t1"}
        assert b.post(f"{base}/{pb}/bookmarks",json=body).status_code == 404
        for _ in range(2):
            assert a.post(f"{base}/{pa}/bookmarks",json=body).status_code == 200
        assert len(a.get(f"{base}/{pa}").json()["bookmarks"]) == 1
    manager.executor.shutdown(wait=True)


def test_document_prompt_reads_explicit_citation_ranges_in_order():
    import pytest
    from fastapi import HTTPException
    from src.web.project_workspace import document_prompt

    body = ''.join(f'记录-{i}'.ljust(1500, '。') for i in range(1, 13))
    answer = document_prompt('记录.txt', body, '请展开来源段 [9] 至 [12]。')
    assert all(f'[{i}] 记录-{i}' in answer for i in range(9, 13))
    for question in ('请展开来源段 [3] 至 [12]。', '请对照来源段 [12] 到 [9]。'):
        with pytest.raises(HTTPException) as exc:
            document_prompt('记录.txt', body, question)
        assert exc.value.status_code == 422
