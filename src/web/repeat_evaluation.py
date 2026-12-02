"""Interpret an explicit request for independent runs of the read-only evaluation."""
from dataclasses import dataclass
import json
import re

from src.agent.contracts.decision import FinishDecision
from src.agent.pi_runtime.provider import ModelProviderAdapter
from .decision_request import DecisionAdmissionError


_COUNT = re.compile(r"(?<![\d.])([-+−]?\d+(?:\.\d+)?|[零一二两三四五六七八九十百点]+)\s*(?:次|遍|回|轮)"
                    r"|(?<![\w.])([-+−]?\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten)"
                    r"\s+(?:independent\s+)?(?:runs?|times|passes|rounds|evaluations)\b"
                    r"|\b(twice|thrice)\b", re.I)
_VALUES = {'两': 2, '二': 2, '三': 3, 'two': 2, 'three': 3, 'twice': 2, 'thrice': 3, '2': 2, '3': 3}
_ALTERNATE = re.compile(r"(?:\d+|[零一二两三四五六七八九十百]+|\b(?:one|two|three|four|five|six|seven|eight|nine|ten))"
                        r"\s*(?:[-–—~至到或]|or\b|to\b)\s*$", re.I)


def repeat_count(query):
    """A count is only an offered quantity. It cannot request a repeat by itself."""
    counts = {None if _ALTERNATE.search(query, max(0, match.start() - 48), match.start())
              else _VALUES.get(match[match.lastindex].lower())
              for match in _COUNT.finditer(query)}
    return counts.pop() if len(counts) == 1 else None


@dataclass(frozen=True)
class RepeatEvaluation:
    count: int
    series: str
    run: int = 1

    def metadata(self):
        return {'series': self.series, 'count': self.count, 'run': self.run}

    def validate(self, envelope, molecular_input, selected):
        from src.web.default_tool_selection import eligible_default_question
        if (not envelope.enable_tools or self.count != repeat_count(envelope.query)
                or type(self.run) is not int or not 1 <= self.run <= self.count
                or not eligible_default_question(envelope.query)
                or molecular_input.blocks_execution
                or len(molecular_input.valid_smiles) + int(selected is not None) != 1):
            raise DecisionAdmissionError('request_clarification_required')


async def review_repeat(model, mode, query, count, *, timeout_seconds, max_tokens, input_budget):
    """Select whole-task intent. Scientific identity and repeat bounds come from the server."""
    response = await ModelProviderAdapter(model, mode).request(
        [{'role': 'user', 'content': json.dumps({'request': query, 'offered_count': count}, ensure_ascii=False)}],
        timeout_seconds, system_message={'role': 'system', 'content':
            'Decide whether the user explicitly requests independent executions of the complete molecular '
            'evaluation workflow on ONE molecule, to compare consistency across the runs. The scientific '
            'workflow includes descriptors, drug-likeness, ADMET, activity, reverse target and target search. '
            'The offered count is not permission. Return a version 1 finish/chat decision with empty evidence_ids. '
            'Use exactly repeat for this whole task and other for questions about earlier runs, an example, '
            'a single endpoint, additional tasks, exclusions, a conditional request, or any ambiguity. '
            'Do not choose inputs or request execution.'},
        temperature=0, max_tokens=max_tokens, input_budget=input_budget)
    decision = response.decision
    return (response.success and isinstance(decision, FinishDecision) and decision.response_kind == 'chat'
            and not decision.evidence_ids and decision.text.strip() == 'repeat')
