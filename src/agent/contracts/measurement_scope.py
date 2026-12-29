"""Bind reviewed measurement fields and card operands to the original request."""
from dataclasses import dataclass
from typing import get_args

from .descriptor_request import Metric, explicit_descriptor_metrics
from .displayed_row import descriptor_positions, literal_ordinal, literal_row_position


def scope_span(original, value):
    if not isinstance(value, str):
        raise ValueError
    text = value.strip(' \t\r\n，,。.!！;；?？')
    if not text or original.count(text) != 1:
        raise ValueError
    return text


def complete_spans(original, spans):
    """No gaps for an omitted condition, operand or last-minute cancellation."""
    cursor = 0
    for text in sorted(spans, key=original.index):
        start = original.index(text)
        if start < cursor or original[cursor:start].strip(' \t\r\n，,。.!！;；?？'):
            raise ValueError
        cursor = start + len(text)
    if original[cursor:].strip(' \t\r\n，,。.!！;；?？'):
        raise ValueError


def metric_sources(text, metrics, rows, decision):
    """Bind additional fields to actual phrases, leaving their interpretation to Pi."""
    named = set(explicit_descriptor_metrics(text))
    fields = set(metrics)
    if 'metric_refs' not in decision:
        if named and fields - named:
            raise ValueError
        return ()
    refs = decision['metric_refs']
    if not isinstance(refs, dict) or refs.keys() != fields:
        raise ValueError
    quotes = []
    for field in metrics:
        phrase = scope_span(text, refs[field])
        if (not any(c.isalpha() for c in phrase) or phrase in rows
                or any(phrase in quoted or quoted in phrase for _, quoted in quotes)
                or set(explicit_descriptor_metrics(phrase)) != (named & {field})):
            raise ValueError
        quotes.append((field, phrase))
    return tuple(quotes)


@dataclass(frozen=True)
class CardMeasurement:
    position: int
    reference: str | None
    measure: str
    fields: tuple[tuple[str, str], ...]
    holds: tuple[tuple[str, str], ...]

    @property
    def metrics(self):
        return tuple(name for name, _ in self.fields)

    def record(self):
        return dict(intent='card_work', position=self.position, reference=self.reference, measure=self.measure,
                    tool='property_calculator', metrics=list(self.metrics), metric_refs=dict(self.fields),
                    hold=[dict(tool=tool, text=text) for tool, text in self.holds])

    @classmethod
    def bind(cls, query, decision, *, count, selected):
        from src.agent.utils.validators import InputValidator

        if (not isinstance(decision, dict) or set(decision) != {
                'intent', 'position', 'reference', 'measure', 'tool', 'metrics', 'metric_refs', 'hold'}
                or decision['intent'] != 'card_work' or decision['tool'] != 'property_calculator'):
            raise ValueError('invalid_card_request')
        position = decision['position']
        if (type(count) is not int or type(position) is not int or not 1 <= position <= count <= 32
                or selected is not None and (type(selected) is not int or selected != position)):
            raise ValueError('invalid_card_position')
        measure = scope_span(query, decision['measure'])
        ref = decision['reference']
        ordinal = None
        if ref is not None:
            ref = scope_span(measure, ref)
            ordinal = literal_ordinal(ref) or literal_row_position(ref, count)
            if ordinal is None and ref.count('#') == 1:
                label, _, key = ref.partition('#')
                if not any(c.isdecimal() for c in label):
                    ordinal = literal_row_position(key.strip(), count)
            if ordinal is None and any(c.isdecimal() for c in ref):
                # A numeric reference must be a complete row key. A malformed
                # number must never be treated as the implicit clicked card.
                raise ValueError('invalid_card_position')
        positions = descriptor_positions(query, count)
        if (selected is None and ordinal != position or ordinal is not None and ordinal != position
                or positions and positions != [position]
                or InputValidator().analyze_molecular_input(query).potential_smiles):
            raise ValueError('conflicting_card_operand')
        fields, refs = decision['metrics'], decision['metric_refs']
        if (not isinstance(fields, list) or not fields or not isinstance(refs, dict)
                or any(key not in get_args(Metric) for key in fields)
                or len(set(fields)) != len(fields) or set(fields) != refs.keys()
                or not set(explicit_descriptor_metrics(measure)) <= set(fields)):
            raise ValueError('invalid_card_fields')
        phrases = metric_sources(measure, fields, (), decision)
        if ref and any(ref in phrase or phrase in ref for _, phrase in phrases):
            raise ValueError('invalid_card_field_reference')
        other = measure.replace(ref, ' ', 1) if ref else measure
        for _, phrase in phrases:
            other = other.replace(phrase, ' ', 1)
        if any(c.isdecimal() for c in other):
            raise ValueError('unbound_card_number')
        if not isinstance(decision['hold'], list):
            raise ValueError('invalid_card_hold')
        holds = []
        for hold in decision['hold']:
            if (not isinstance(hold, dict) or set(hold) != {'tool', 'text'}
                    or hold['tool'] not in ('drug_likeness_assessment', 'admet_predictor',
                                            'target_database_search', 'activity_predictor',
                                            'reverse_target_predictor', 'llm_molecular_generator')):
                raise ValueError('conflicting_card_hold')
            holds.append((hold['tool'], scope_span(query, hold['text'])))
        complete_spans(query, [measure, *(text for _, text in holds)])
        return cls(position, ref, measure, phrases, tuple(holds))
