"""Explicit semantic replies for fixtures testing queue, worker and persistence contracts."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.system.model_lifecycle import ModelRequestGate


def workflow_host(monkeypatch, compiler, skill, tools, *, smiles=(), gate=None, endpoints=("run",)):
    from src.web import workflow_scope

    pending = []

    async def read(model, mode, prompt, payload, **limits):
        assert 'review_workflow_scope' in prompt and payload['endpoint'] in endpoints
        assert payload['original_message'] and payload['skill_name'] in (skill, None)
        assert payload['verify'] is bool(pending)
        if pending:
            assert payload == dict(pending.pop(), verify=True)
        else:
            pending.append(payload)
        return dict(intent='execute', workflow=skill, tools=list(tools), smiles=list(smiles), held=[])

    monkeypatch.setattr(workflow_scope, '_read_decision', read)
    return SimpleNamespace(
        _create_supervisor_agent=compiler, model=object(), _refresh_llm_config_from_env=AsyncMock(),
        model_request_gate=gate or ModelRequestGate(),
        chat_handler=SimpleNamespace(_input_limit=lambda: 12000, _model_max_tokens=lambda model: 700),
        decision_runtime=SimpleNamespace(max_model_requests=2, wire_mode='native'))


def property_host(monkeypatch, gate=None):
    """Real compiler with fixed, independently checked measurement replies."""
    from src.agent.supervisor import SupervisorAgent
    from tests.agent.test_supervisor_delegation import build_registry

    registry, tools = build_registry()

    return workflow_host(
        monkeypatch, lambda: SupervisorAgent(tools=tools, tool_registry=registry),
        "comprehensive_evaluation", ["property_calculator"], smiles=["CCO"], gate=gate,
    )
