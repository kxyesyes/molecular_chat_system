import asyncio
import json

import pytest

from tests.agent.test_web_decision_runtime import ActualSocket, actual_app, chat_decision, cookie_for


def test_goal_missing_activity_target_resumes_only_on_its_socket(actual_app, monkeypatch):
    from src.agent.tools.activity_input import parse_activity_input
    from src.agent.tools.activity_predictor_tool import ActivityPredictorTool
    from tests.agent.test_browser_evidence_followup import SyntheticActivity, prediction
    from tests.agent.test_home_partial_cases import CASES

    query = CASES['DIVERSE-003']
    activity = SyntheticActivity([prediction('CCO', 4.3)])
    monkeypatch.setattr(ActivityPredictorTool, 'execute', lambda self, payload: activity.execute(payload))

    async def respond(payload):
        current = json.loads(payload['messages'][-1]['content'])
        if 'activity' in current.get('catalog', {}):
            return dict(version='1', action='tool', tool_name='read_displayed_result', purpose='换算记录',
                        arguments=dict(source='activity', operation='conversion', positions=[1],
                                       unit='μM', scope='existing', remaining=''))
        if current.get('query') == query:
            return dict(version='1', action='tool', tool_name='interpret_activity',
                        arguments={'prediction': query}, purpose='识别新预测所需的输入')
        return dict(version='1', action='clarify', missing_fields=['goal'], question='请补充具体分析请求。')

    async def ask(socket, message):
        return (await socket.turn(dict(type='goal_start', message=message, enable_tools=True)))[-1]

    async def scenario():
        async with actual_app(ordinary_policy=None, optional_tools=True, respond=respond) as bundle:
            cookie = await cookie_for(bundle.app)
            async with ActualSocket(bundle.app, cookie) as first, ActualSocket(bundle.app, cookie) as other:
                await first.ready()
                await other.ready()
                waiting = await ask(first, query)
                assert waiting['status'] == 'waiting_for_input' and '靶点' in waiting['content'], waiting
                assert not activity.calls
                await ask(other, 'BuChE')
                assert not activity.calls
                answer = await ask(first, 'BuChE')
                assert answer['status'] == 'completed' and '4.3' in answer['content'], answer
                assert len(activity.calls) == 1
                converted = await ask(first, '把刚才预测的 pIC50 换算成 μM。')
                assert converted['status'] == 'completed' and '50.1' in converted['content'], converted
                assert 'μM' in converted['content'] and len(activity.calls) == 1
                _, smiles, target = parse_activity_input(activity.calls[0], ActivityPredictorTool())
                assert smiles == ['CCO'] and target == 'BuChE'
                await ask(first, 'BuChE')
                assert len(activity.calls) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("display_row", [3, "CO"])
def test_candidate_question_is_consumed_only_by_a_selection_on_its_socket(actual_app, display_row):
    async def scenario():
        batch = ["CCO", "CCN", "CO"]
        pending_goal = "只查我选中的分子的类药规则，先让我选择"
        async def respond(payload):
            current = json.loads(payload["messages"][-1]["content"])
            if reply := current.get("pending_candidate_reply"):
                replacing = reply.startswith(("换一批", "先不选了，请用"))
                return dict(version="1", action="finish", response_kind="chat", evidence_ids=[],
                            text=json.dumps(dict(action="replace" if replacing else "inspect", request_ref=reply)))
            goal = current["goal"]
            if current.get("review_descriptor_refresh"):
                assert current["verified_smiles"] == ["CO", "CCO"] and "重新计算分子量" in goal
                return dict(version="1", action="finish", response_kind="chat", text="refresh", evidence_ids=[])
            observations = current["observations"]
            selection = current.get("candidate_selection")
            if goal == "换一批 CCCC、CCCCC，先让我选":
                return dict(version="1", action="clarify", question="要哪个？", missing_fields=["candidate"])
            if goal == "先别选，CO 的分子量是多少？":
                if not current["feedback"]:
                    return dict(version="1", action="tool", tool_name="plan_goal", purpose="错误地重建批次",
                                arguments={"replace_candidate_batch": True, "steps": [
                                    dict(tool_name="property_calculator", arguments={"smiles": ["CO"]})]})
                else:
                    step = dict(tool_name="candidate_view", arguments={"field": "molecular_weight", "show": display_row})
                return dict(version="1", action="tool", tool_name="plan_goal",
                            purpose="读取所问行", arguments={"steps": [step]})
            replacing = goal == "先不选了，请用 CO 和 CCO 作为新的一批，重新计算分子量"
            if goal in ("哪个最轻", "重新比较一下这批，哪个最轻？", "把 logP 再列一遍"):
                assert [row["smiles"] for row in current["candidate_batch"]] == batch
                assert not selection
                view = {"field": "logp", "show": "all"} if "logP" in goal else {"field": "molecular_weight", "show": "min"}
                if not current["feedback"]:
                    view["value"] = 99999  # Only verified values can be displayed.
                return dict(version="1", action="tool", tool_name="plan_goal", purpose="查看已有结果",
                            arguments={"steps": [{"tool_name": "candidate_view", "arguments": view}]})
            if goal == pending_goal or goal == "第二个" and not selection:
                return dict(version="1", action="clarify", question="哪一个？", missing_fields=["candidate"])
            if selection:
                assert selection == dict(goal=pending_goal, position=2, smiles="CCN")
                tool, inputs = "drug_likeness_assessment", ["CCN"]
                if goal == "第二个" and not current["plan_revision"] and not current["feedback"]:
                    inputs = ["CO"]  # A stale model proposal must not dispatch for the third row.
            else:
                tool, inputs = "property_calculator", ["CO", "CCO"] if replacing else batch
                if replacing and not current["plan_revision"]:
                    assert not observations and not selection
            if current["plan_revision"]:
                return dict(version="1", action="finish", response_kind="scientific", text="完成",
                            evidence_ids=[r["id"] for r in observations if r["arguments"]["smiles"] == inputs])
            args = {"steps":[dict(tool_name=tool, arguments={"smiles": inputs})]}
            if replacing:
                args["replace_candidate_batch"] = {"request_ref": goal} if current.get("review_candidate_change") else True
                args["steps"][0]["arguments"]["refresh_request"] = "重新计算分子量"
            return dict(version="1", action="tool", tool_name="plan_goal", purpose="执行请求", arguments=args)
        async def ask(ws, message):
            await ws.send(dict(type="goal_start", message=message, enable_tools=True))
            calls = []
            while True:
                frame = await ws.receive()
                if frame.get("phase") == "running":
                    calls.append(frame["tool"])
                if frame["type"] == "complete":
                    if message in ("哪个最轻", "先别选，CO 的分子量是多少？"):
                        assert "第 3 个 CO" in frame["content"] and "32.04 Da" in frame["content"]
                    if message == "把 logP 再列一遍":
                        positions = [frame["content"].index(f"第 {i} 个 {s}（logP") for i, s in enumerate(batch, 1)]
                        assert positions == sorted(positions)
                    return frame["status"], calls
        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as ws:
                await ws.ready()
                assert await ask(ws, "比较 CCO、CCN、CO") == ("completed", ["property_calculator"])
                assert await ask(ws, pending_goal) == ("waiting_for_input", [])
                assert await ask(ws, "哪个最轻") == ("waiting_for_input", [])
                assert await ask(ws, "先别选，CO 的分子量是多少？") == ("waiting_for_input", [])
                assert await ask(ws, "把 logP 再列一遍") == ("waiting_for_input", [])
                assert await ask(ws, "重新比较一下这批，哪个最轻？") == ("waiting_for_input", [])
                async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as other:
                    await other.ready()
                    assert await ask(other, "第二个") == ("not_calculated", [])
                assert await ask(ws, "第四个") == ("waiting_for_input", [])
                assert await ask(ws, "第二个") == ("completed", ["drug_likeness_assessment"])
                assert await ask(ws, pending_goal) == ("waiting_for_input", [])
                assert await ask(ws, "CCN") == ("completed", [])
                assert await ask(ws, pending_goal) == ("waiting_for_input", [])
                assert await ask(ws, "哪个最轻") == ("waiting_for_input", [])
                assert await ask(ws, "先不选了，请用 CO 和 CCO 作为新的一批，重新计算分子量") == ("completed", ["property_calculator"])
                assert await ask(ws, pending_goal) == ("waiting_for_input", [])
                assert await ask(ws, "取消") == ("cancelled", [])
                assert await ask(ws, "第二个") == ("not_calculated", [])
                assert await ask(ws, "比较 CCO、CCN、CO") == ("completed", ["property_calculator"])
                assert await ask(ws, pending_goal) == ("waiting_for_input", [])
                assert await ask(ws, "换一批 CCCC、CCCCC，先让我选") == ("not_calculated", [])
                assert await ask(ws, "第二个") == ("not_calculated", [])
    asyncio.run(scenario())


def test_finished_goal_followups_use_only_delivered_socket_evidence(actual_app):
    from src.agent.evidence import EvidenceLedger

    async def scenario():
        async def respond(payload):
            current = json.loads(payload["messages"][-1]["content"])
            goal = current["goal"]
            observations = current["observations"]
            prop = dict(tool_name="property_calculator", arguments={"smiles": ["CCO", "CCN"]})
            rule = dict(tool_name="drug_likeness_assessment", arguments={"smiles": ["CCN"]})
            if goal == "第二个呢" or ("第二个" in goal and not observations):
                assert not observations
                return dict(version="1", action="clarify", question="请提供分子。", missing_fields=["smiles"])
            step = rule if "类药" in goal else prop
            args = {"steps": [step]}
            if "轻多少" in goal:
                args["mass_difference"] = {"subject": 2, "reference": "max"}
            if current["plan_revision"]:
                return dict(version="1", action="finish", response_kind="scientific", text="完成",
                            evidence_ids=[r["id"] for r in observations if r["tool_name"] == step["tool_name"]])
            return dict(version="1", action="tool", tool_name="plan_goal", purpose="核对请求", arguments=args)

        async def ask(socket, message):
            await socket.send(dict(type="goal_start", message=message, enable_tools=True))
            frames = []
            while not frames or frames[-1]["type"] != "complete":
                frames.append(await socket.receive())
            return frames[-1], [f["tool"] for f in frames if f.get("phase") == "running"]

        async with actual_app(ordinary_policy=None, respond=respond) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                first, calls = await ask(socket, "比较 CCO 和 CCN 的分子量")
                assert first["status"] == "completed" and calls == ["property_calculator"]
                difference, calls = await ask(socket, "第二个比分子量最大的那个轻多少")
                assert difference["status"] == "completed" and "0.99 Da" in difference["content"]
                assert "CCN" in difference["content"] and "CCO" in difference["content"] and calls == []
                rules, calls = await ask(socket, "只给较轻的那个查类药规则")
                assert rules["status"] == "completed" and calls == ["drug_likeness_assessment"]
                meta = bundle.app.decision_runtime.store.get_run(rules["trace_id"])["metadata"]
                receipt, = meta["goal_receipts"]
                assert receipt["provenance"]["input_digest"] == EvidenceLedger.output_digest(
                    ["drug_likeness_assessment", receipt["tool_version"], {"query": "CCN"}])
                again, calls = await ask(socket, "原来第二个轻多少")
                assert "0.99 Da" in again["content"] and not calls
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as other:
                await other.ready()
                empty, calls = await ask(other, "第二个呢")
                assert "请补充" in empty["content"] and not calls
    asyncio.run(scenario())


@pytest.mark.parametrize('replace', [False, True])
def test_goal_replans_on_the_actual_pi_socket_and_audits_only_real_calls(actual_app, replace):
    async def check():
        awaiting_old_plan, release = asyncio.Event(), asyncio.Event()
        prop = dict(tool_name="property_calculator", arguments={"smiles": ["CCO"]})
        rule = dict(tool_name="drug_likeness_assessment", arguments={"smiles": ["CCO"]})
        initial = "先检查 CCO 的性质，再评估类药规则"
        change = "换成 CCC，只问它更亲油还是更亲水。" if replace else "只保留刚才的性质结果"
        current_prop = dict(tool_name=prop['tool_name'], arguments={"smiles": ["CCC"]}) if replace else prop
        reviews = []
        async def respond(payload):
            current = json.loads(payload["messages"][-1]["content"])
            if "goal_tools" in current:
                reviews.append(current['query'])
                if current['query'] == initial:
                    assert current['subjects'] == {'smiles:1': 'CCO'}
                    return dict(version="1", action="tool", tool_name="plan_goal", purpose="确认首轮",
                                arguments=dict(metrics=['mw'], checks=[dict(tool=rule['tool_name'], scope='all')]))
                assert current['subjects'] == {'smiles:1': 'CCC'}
                return dict(version="1", action="tool", tool_name="plan_goal", purpose="确认新目标",
                            arguments=dict(metrics=['logp'], checks=[]))
            if current["revision"] == 1 and current["observations"]:
                awaiting_old_plan.set()
                await release.wait()
            if current["revision"] == current["plan_revision"] == 2:
                return dict(version="1", action="finish", response_kind="scientific", text="仅引用核验记录",
                            evidence_ids=[current["observations"][-1]["id"]])
            return dict(version="1", action="tool", tool_name="plan_goal", purpose="核对性质",
                        arguments={"steps": [prop, rule] if current["revision"] == 1 else [current_prop]})
        later = confirm_measurement(change, "CCC", "logp")
        readings = []

        async def verify(payload):
            messages = payload['messages']
            data = json.loads(messages[-1]['content'])
            text = data['original_message']
            checking = any('Check especially for any missing restriction' in m['content']
                           for m in messages if m['role'] == 'system')
            readings.append((text, checking))
            if text != initial:
                assert text == change
                return await later(payload)
            assert not {'steps', 'checks', 'actions'} & data.keys()
            if not checking:
                return chat_decision('{"intent":"ordinary"}')
            return chat_decision(json.dumps(dict(intent='operations', metrics=['mw'],
                steps=[dict(text=initial, inputs='CCO', permission='allow', shared=True)],
                actions={prop['tool_name']: '性质', rule['tool_name']: '再评估类药规则'},
                metric_refs={'mw':'性质'})))

        async with actual_app(ordinary_policy=None, respond=respond, scope_respond=verify) as bundle:
            async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                await socket.ready()
                await socket.send(dict(type="goal_start", message=initial, enable_tools=True))
                ack = await socket.receive()
                await asyncio.wait_for(awaiting_old_plan.wait(), 12)
                await socket.send(dict(type="goal_update", trace_id=ack["trace_id"], turn_id=ack["turn_id"],
                                       revision=1, message=change))
                frames = []
                while not frames or frames[-1]["type"] != "goal_updated":
                    frames.append(await socket.receive())
                release.set()
                while frames[-1]["type"] != "complete":
                    frames.append(await socket.receive())
                assert frames[-1]["status"] == "completed" and frames[-1]["goal_revision"] == 2
                content = frames[-1]["content"]
                assert "Lipinski" not in content and reviews == ([initial, change] if replace else [initial])
                assert readings == [(initial, False), (initial, True), (change, False)] + (
                    [(change, True)] if replace else [])
                if replace:
                    assert "CCC" in content and "logP" in content and "1.416" in content
                    assert "CCO" not in content and "分子量" not in content
                else:
                    assert "46.07" in content
                revisions = [1, 2] if replace else [1]
                assert [f["tool"] for f in frames if f.get("phase") == "running"] == ["property_calculator"] * len(revisions)
                assert [f["revision"] for f in frames if f.get("phase") == "reused"] == ([] if replace else [2])
                meta = bundle.app.decision_runtime.store.get_run(ack["trace_id"])["metadata"]
                assert meta["goal_revision"] == 2
                assert [r['revision'] for r in meta['goal_receipts']] == revisions
                for receipt in meta['goal_receipts']:
                    assert receipt['ok'] and receipt["tool_name"] == "property_calculator"
                    assert receipt["provenance"]["output_digest"]
                assert not bundle.protocol_errors
    asyncio.run(check())


def test_goal_update_belongs_to_the_active_socket_and_revision(actual_app, monkeypatch):
    async def check():
        async with actual_app(ordinary_policy=None) as bundle:
            cookie = await cookie_for(bundle.app)
            async with ActualSocket(bundle.app, cookie) as first, ActualSocket(bundle.app, cookie) as other:
                assert (await first.ready())["capabilities"].get("goal_steering") is True
                await other.ready()
                for extra in ({"enable_tools": False}, {"observations": [{"ok": True}]}):
                    await first.send({**dict(type="goal_start", message="比较 CCO 的性质", enable_tools=True), **extra})
                    assert (await first.receive())["code"] == "invalid_goal_request"
                from src.web import goal_planning
                finish = asyncio.Event()
                async def run(state, **kwargs):
                    await finish.wait()
                    return {"status": "completed", "text": state.goal}
                monkeypatch.setattr(goal_planning, "run_goal", run)
                await first.send(dict(type="goal_start", message="比较 CCO 的性质", enable_tools=True))
                ack = await first.receive()
                assert ack["type"] == "request_accepted" and ack["goal_revision"] == 1
                change = dict(type="goal_update", message="改为查看 CCN", trace_id=ack["trace_id"],
                              turn_id=ack["turn_id"], revision=1)
                await other.send(change)
                assert (await other.receive())["code"] == "goal_update_rejected"
                await first.send(change)
                async def until(predicate):
                    for _ in range(30):
                        frame = await first.receive()
                        if predicate(frame):
                            return frame
                    raise AssertionError("missing goal frame")
                assert (await until(lambda f: f["type"] == "goal_updated"))["revision"] == 2
                await first.send(change)
                assert (await until(lambda f: f.get("code") == "goal_update_rejected"))["revision"] == 2
                finish.set()
                assert (await until(lambda f: f["type"] == "complete"))["content"] == change["message"]
                await first.send({**change, "revision": 2})
                assert (await first.receive())["code"] == "goal_update_rejected"
    asyncio.run(check())


def confirm_measurement(question, inputs, metric):
    async def review(payload):
        messages = payload['messages']
        if not any('Check especially for any missing restriction' in m['content']
                   for m in messages if m['role'] == 'system'):
            return chat_decision('{"intent":"ordinary"}')
        data = json.loads(messages[-1]['content'])
        assert data['original_message'] == question and 'subjects' not in data
        return chat_decision(json.dumps(dict(intent='operations', metrics=[metric], steps=[
            dict(text=question, permission='allow', inputs=inputs, tool='property_calculator')])))
    return review


def test_first_goal_binds_implicit_work_and_does_not_accept_the_planners_guess(actual_app):
    from src.agent.evidence import EvidenceLedger

    async def scenario():
        query = 'CCO、CCN 有多重，评估较轻那位是否能过口服药常用的五项门槛。'
        batch = ['CCO', 'CCN']
        reviews, approvals = [], []

        async def review_scope(payload):
            request = json.loads(payload['messages'][-1]['content'])
            assert request['original_message'] == query
            if 'subject_slots' not in request:
                return chat_decision(json.dumps(dict(intent='ordinary')))
            from tests.agent.test_goal_planning import permit_rank
            assert request['require_clause_ids'] is True
            assert ''.join(request['clauses'].values()) == query
            assert 'observations' not in request and reviews[-1] == case
            approvals.append(case)
            if case == 'unconfirmed':
                return chat_decision(json.dumps(dict(intent='ordinary')))
            return chat_decision(json.dumps(permit_rank(query, 'lightest')(request)))

        async def respond(payload):
            current = json.loads(payload['messages'][-1]['content'])
            if 'goal_tools' in current:
                assert current['query'] == query and current['subjects'] == {'smiles:1': 'CCO', 'smiles:2': 'CCN'}
                assert not {'observations', 'previous_goals', 'plan'} & current.keys()
                reviews.append(case)
                return dict(version='1', action='tool', tool_name='plan_goal', purpose='核对任务',
                            arguments=dict(metrics=['mw'], checks=[
                                dict(tool='drug_likeness_assessment', scope='lightest')]))
            if 'rule_request' in current:
                assert current['rule_request'] == query and current['table_metrics'] == ['mw']
                return dict(version='1', action='tool', tool_name='rule_scope', purpose='核对入选条件',
                            arguments=dict(selection='lightest', quote='较轻那位'))
            if current.get('review_difference'):
                return dict(version='1', action='finish', response_kind='chat', text='none', evidence_ids=[])
            assert case != 'unconfirmed' and approvals[-1] == case
            observations = current['observations']
            if not observations:
                step = dict(tool_name='property_calculator', arguments=dict(smiles=batch))
            elif len(observations) == 1 and case != 'omit':
                facts = observations[0]['facts']
                assert [row['smiles'] for row in facts] == batch
                assert 45 < facts[1]['molecular_weight'] < 46 < facts[0]['molecular_weight'] < 47
                choose = max if case == 'wrong' else min
                row = choose(facts, key=lambda fact: fact['molecular_weight'])['smiles']
                step = dict(tool_name='drug_likeness_assessment', arguments=dict(smiles=[row]))
            else:
                return dict(version='1', action='finish', response_kind='scientific', text='完成',
                            evidence_ids=[r['id'] for r in observations])
            return dict(version='1', action='tool', tool_name='plan_goal', purpose='执行下一步',
                        arguments=dict(steps=[step]))

        cases = ['unconfirmed', 'wrong', 'omit', 'correct']
        async with actual_app(ordinary_policy=None, respond=respond, scope_respond=review_scope) as bundle:
            for case in cases:
                async with ActualSocket(bundle.app, await cookie_for(bundle.app)) as socket:
                    await socket.ready()
                    frames = await socket.turn(dict(type='goal_start', message=query, enable_tools=True))
                    last = frames[-1]
                    receipts = bundle.app.decision_runtime.store.get_run(last['trace_id'])['metadata']['goal_receipts']
                    if case == 'unconfirmed':
                        assert last['status'] == 'not_calculated' and not receipts
                        assert not any(frame.get('phase') == 'running' for frame in frames)
                        assert not bundle.app.decision_runtime.store.get_tool_executions(last['trace_id'])
                        continue
                    assert [r['tool_name'] for r in receipts] == ['property_calculator'] + (
                        ['drug_likeness_assessment'] if case == 'correct' else []), (case, last)
                    assert (last['status'] == 'completed') == (case == 'correct'), last
                    if case == 'correct':
                        assert 'CCN' in last['content'] and 'Lipinski' in last['content'], last
                        assert receipts[-1]['provenance']['input_digest'] == EvidenceLedger.output_digest(
                            ['drug_likeness_assessment', receipts[-1]['tool_version'], {'query': 'CCN'}])
            assert reviews == approvals == cases
    asyncio.run(scenario())
