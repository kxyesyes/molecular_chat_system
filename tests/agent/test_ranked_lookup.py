"""Real descriptor and RAG adapters, synthetic source, scripted decisions."""
import json

import pytest

from src.agent.contracts.decision import FinishDecision, ToolDecision
from src.agent.contracts.errors import AgentErrorCode, AgentExecutionError
from src.agent.decision_transport import DecisionResponse
from src.agent.persistence import SQLiteAgentStateStore
from src.agent.tools.property_calculator import PropertyCalculator
from src.agent.tools.rag_search_tool import RAGSearchTool
from tests.agent.pi_web_support import PlannedWebModel, cleanup_web_handlers, make_web_handler, run_web_turn
from tests.agent.test_rag_tool_contract import InjectedService, record


SEARCH = '先计算 CCO 和 CCN 的分子量，再仅用其中分子量较小的那个去本地分子库检索两条相似记录。请列出两者的分子量、选中的 SMILES、命中记录名和相似度。'
HOLD = '先计算 CCO 和 CCN 的分子量，列出两者的分子量并指出较小的那个。不要在本地分子库检索任何分子。'


@pytest.mark.parametrize("case", [
    "search", "hold", "larger", "wrong_row", "missing_read", "conflict", "extra_input",
    "global", "wrong_metric", "wrong_count", "whole_search", "whole_hold", "bad_list", "missing_list",
    "partial_roles", "incomplete_review", "wrong_envelope", "disabled", "old_hold",
    "invalid_output", "wrong_id", "late", "tie", "threshold", "unit", "count",
])
def test_ranked_lookup(tmp_path, monkeypatch, case):
    hold = case in ("hold", "old_hold", "whole_hold")
    query = HOLD if hold else SEARCH
    if case == "larger":
        query = query.replace("较小", "较大")
    if case == "unit":
        query = query.replace("再仅用", "低于 2 Da 时再仅用")
    if case == "count":
        query = query.replace("两条", "2 条")
    if case == "extra_input":
        query = query.replace("CCN", "CCN 和 C1CC")
    if case == "tie":
        query = query.replace("CCN", "COC")
    if case == "threshold":
        query = query.replace("再仅用", "仅当低于 40 Da 时再用")
    if case == "global":
        query += "先别执行任何操作。"
    physical, reads, decisions = [], [], []
    calculator = PropertyCalculator()
    calculate = calculator.calculate_properties

    def counted(smiles, **options):
        physical.append(smiles)
        return calculate(smiles, **options)

    monkeypatch.setattr(calculator, "calculate_properties", counted)
    hits = [dict(record(), SMILES=s, Name=f"Row-{i}", similarity_score=score, source_index=i,
                 provenance=dict(record()["provenance"], vector_label=i))
            for i, (s, score) in enumerate([("CCO", 0.91), ("CCC", 0.72)])]
    service = InjectedService(hits)

    class Reader(PlannedWebModel):
        async def decide(self, messages, **kwargs):
            data = json.loads(messages[-1]["content"])
            tool = "review_operations"
            if case == "late" and data.get("original_message") == "全部暂停":
                return DecisionResponse(FinishDecision(version="1", action="finish", response_kind="chat",
                    text='{"intent":"pause"}', evidence_ids=[]), None, "stop", {})
            if "observations" in data:
                decisions.append(data)
                row = 1 if case in ("larger", "wrong_row") else 2
                tool = "plan_goal"
                args = dict(evidence_id=data["observations"][0]["id"], row=row,
                            query=["CCO", "CCN"][row - 1], k=2)
                if case == "wrong_id":
                    args["evidence_id"] = "other"
                if case == "late":
                    handler.web_turns[-1].goal.revise("全部暂停")
            else:
                reads.append(data)
                if case == "global":
                    args = dict(intent="inspect", area="pause_all")
                elif len(reads) == 1:
                    # Replay the two observed misroutes without granting them a fallback.
                    area = {"partial_roles": "stages", "old_hold": "measure"}.get(case, "ranked_lookup")
                    args = dict(intent="inspect", area=area)
                elif case == "invalid_output":
                    return DecisionResponse(None, AgentExecutionError(AgentErrorCode.INVALID_OUTPUT,
                                            "invalid_output"), None, {})
                elif case in ("old_hold", "wrong_envelope"):
                    args = dict(intent="operations", steps=[
                        dict(permission="allow", tool="property_calculator", text=t, inputs="CCO 和 CCN")
                        for t in data["parts"][:2]] + [dict(permission="hold", text=data["parts"][2],
                        tools=["target_database_search"])], metrics=["mw"])
                else:
                    args = dict(intent="operations", list_id="L1", quantities={"mw": "分子量"},
                                order="max" if case == "larger" else "min", lookup_k=0 if hold else 2,
                                roles=["measure", "display", "hold"] if hold else ["measure", "search", "display"])
                    if case in ("whole_search", "whole_hold", "partial_roles"):
                        args.pop("list_id")
                        args["inputs"] = "CCO 和 CCN" if case == "partial_roles" else query
                    if case == "bad_list":
                        args["list_id"] = "L2"
                    if case == "missing_list":
                        args.pop("list_id")
                    if case == "missing_read" and len(reads) == 3:
                        args.pop("order")
                    if case == "conflict" and len(reads) == 3:
                        args.update(lookup_k=0, roles=["measure", "hold", "display"])
                    if case == "wrong_metric":
                        args["quantities"] = {"logp": "分子量"}
                    if case == "wrong_count":
                        args["lookup_k"] = 3
                    if case == "partial_roles" or (case == "incomplete_review" and len(reads) == 3):
                        args["roles"].pop()
            return DecisionResponse(ToolDecision(version="1", action="tool", tool_name=tool,
                                    purpose="review", arguments=args), None, "scope", {})

    store = SQLiteAgentStateStore(tmp_path / "audit.sqlite")
    handler = make_web_handler([calculator, RAGSearchTool(service)], store, Reader())
    end, frames = run_web_turn(handler, query, enable_rag=case != "disabled", rag_count=2,
                               result_format="summary_details_v1")
    assert reads and all(r["original_message"] == query for r in reads)
    if case in ("whole_search", "whole_hold", "bad_list", "missing_list"):
        assert len(reads) == 2
    if case in ("partial_roles", "old_hold", "wrong_envelope", "incomplete_review"):
        assert len(reads) == (3 if case in ("whole_search", "whole_hold", "bad_list", "missing_list",
    "partial_roles", "incomplete_review") else 2)
        if case == "partial_roles":
            # The actual stages misroute requested clarification, not a retry of the grant.
            assert reads[-1] == {"original_message": query}
    if case == "tie":
        assert physical == ["CCO", "COC"] and not decisions and not service.calls
        assert end["status"] == "partial" and "唯一" in end["content"]
        return
    if case not in ("search", "hold", "larger", "wrong_row", "wrong_id", "late", "count"):
        assert end["status"] != "completed" and not physical and not decisions and not service.calls
        return
    assert physical == ["CCO", "CCN"], (end, reads)
    assert len(reads) == 3 and reads[1] == reads[2] and "proposal" not in reads[2]
    assert reads[1]["retrieval_limit"] == 2 and len(reads[1]["parts"]) == 3
    assert reads[1]["input_lists"] == {"L1": "CCO 和 CCN"}
    assert "holdable_tools" not in reads[1] and "outside_list" not in reads[1]
    receipts = store.get_run(end["trace_id"])["metadata"]["goal_receipts"]
    assert [r["tool_name"] for r in receipts] == ["property_calculator"] + (
        ["rag_search"] if case in ("search", "larger", "count") else [])
    assert all(r["ok"] and r["provenance"]["output_digest"] for r in receipts)
    if not hold:
        decision, = decisions
        rows = decision["observations"][0]["facts"]
        assert [r["smiles"] for r in rows] == physical
        assert rows[0]["value"] == pytest.approx(46.069) and rows[1]["value"] == pytest.approx(45.085)
    if case in ("wrong_row", "wrong_id", "late"):
        assert end["status"] != "completed" and not service.calls and "Row-" not in end["content"]
        return
    assert end["status"] == "completed"
    assert "| `CCO` | 46.07 |" in end["content"] and "| `CCN` | 45.08 |" in end["content"]
    chosen = "CCO" if case == "larger" else "CCN"
    assert f"选中 `{chosen}`" in end["content"]
    terminal = [f for f in frames if f["type"] in ("agent_result", "rag_info", "complete")]
    expected = ["agent_result", "complete"] if hold else ["agent_result", "rag_info", "complete"]
    assert [f["type"] for f in terminal] == expected
    assert terminal[0]["metadata"].get("retrieval_performed", False) is (not hold)
    if hold:
        assert not service.calls and not decisions and "未检索" in end["content"]
    else:
        assert service.calls == [(chosen, 2)]
        assert "| `CCO` | 0.91 | Row-0 |" in end["content"] and "| `CCC` | 0.72 | Row-1 |" in end["content"]
        cards, = [f["molecules"] for f in frames if f["type"] == "rag_info"]
        assert [m["smiles"] for m in cards] == ["CCO", "CCC"]
