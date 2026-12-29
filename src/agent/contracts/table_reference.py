"""Resolve model-selected references against a verified table, before binding a tool."""
import math
from dataclasses import dataclass, field
from typing import get_args

from .descriptor_request import DESCRIPTOR_TOOLS, Metric, explicit_descriptor_metrics
from .displayed_row import literal_row_numbers
from .measurement_scope import scope_span


# These are scientific input/output roles, independent of the user's wording.
PREDICTION_ROLES = {
    'activity_predictor': dict(inputs=['structure', 'target'], outputs=['predicted_activity']),
    'reverse_target_predictor': dict(inputs=['structure'], outputs=['candidate_targets']),
    'admet_predictor': dict(inputs=['structure'], outputs=['admet_endpoints']),
}

HOLDABLE_OPERATIONS = (*DESCRIPTOR_TOOLS, 'admet_predictor', 'activity_predictor',
                       'reverse_target_predictor', 'target_database_search')


@dataclass(frozen=True)
class TableOffer:
    row_count: int
    tools: tuple[str, ...]
    # Internal only. Two views of equal size need not assign the same ordinal.
    evidence_digest: str
    fields: tuple[str, ...]
    selected_position: int | None
    previous_field: str | None
    # Never include values or proposed winners in a model review. A rank
    # requires a complete numerical column on this exact verified view.
    raw_columns: tuple[tuple[str, tuple[float, ...]], ...] = ()
    printed_order: tuple[int, ...] = ()
    structures: tuple[str, ...] = field(default=(), repr=False)

    def select(self, basis, ranks):
        """Map one-based positions to displayed rows. Count negative ranks from the end."""
        size = self.row_count
        if ranks == 'middle':
            if size % 2 == 0:
                raise ValueError
            ranks = [size // 2 + 1]
        elif ranks == 'selected':
            if basis != 'display':
                raise ValueError
            # Selection is stored as an original ID, even in a sorted view.
            if type(self.selected_position) is not int or not 1 <= self.selected_position <= size:
                raise ValueError
            return (self.selected_position,)
        if (not isinstance(ranks, list) or not 1 <= len(ranks) <= size
                or any(type(n) is not int or not 1 <= abs(n) <= size for n in ranks)):
            raise ValueError
        indices = tuple(n - 1 if n > 0 else size + n for n in ranks)
        if len(set(indices)) != len(indices):
            raise ValueError
        if basis == 'display' and self.printed_order:
            return tuple(self.printed_order[i] for i in indices)
        if basis in ('display', 'original'):
            return tuple(i + 1 for i in indices)
        if not isinstance(basis, str) or basis not in self.fields:
            raise ValueError
        values = dict(self.raw_columns).get(basis)
        if not values or len(values) != size:
            raise ValueError
        order = sorted(range(size), key=values.__getitem__)
        if any(values.count(values[order[i]]) != 1 for i in indices):
            raise ValueError
        return tuple(order[i] + 1 for i in indices)

    def bind_reference(self, ref, token, numbers, *, excluded=()):
        """Bind an exact source span to rows, independently of any permission to use them."""
        from .displayed_row import literal_ordinal, literal_row_position

        literal = literal_ordinal(token) or literal_row_position(token, self.row_count)
        if isinstance(ref, str):
            if not literal or not 1 <= literal <= self.row_count:
                raise ValueError
            return (literal,), (token, 'original' if self.printed_order else 'display', (literal,))
        if not isinstance(ref, dict) or ref.keys() != {'quote', 'basis', 'ranks'}:
            raise ValueError
        basis, ranks = ref['basis'], ref['ranks']
        if not any(c.isalnum() for c in token):
            raise ValueError
        named_fields = explicit_descriptor_metrics(token)
        if named_fields and named_fields != ('mw' if basis == 'molecular_weight' else basis,):
            raise ValueError
        if ranks == 'remaining':
            if not excluded or basis not in ('display', 'original') or numbers or literal is not None:
                raise ValueError
            labels = self.printed_order if basis == 'display' and self.printed_order else range(1, self.row_count + 1)
            chosen = tuple(i for i in labels if i not in excluded)
            if not chosen:
                raise ValueError
        else:
            chosen = self.select(basis, ranks)
            # A written rank constrains the selection, not the resulting row ID.
            if numbers or literal is not None:
                if basis in ('display', 'original'):
                    expected = self.select('original', ranks)
                else:
                    expected = tuple(abs(n) for n in ranks) if isinstance(ranks, list) else ()
                if numbers and tuple(numbers) != expected:
                    raise ValueError
                if literal is not None and (basis not in ('display', 'original') or expected != (literal,)):
                    raise ValueError
        return chosen, (token, basis, tuple(ranks) if isinstance(ranks, list) else ranks)


@dataclass(frozen=True)
class RowPartition:
    """A model assigns roles. Only complete, original clauses can supply work."""
    task: str
    roles: tuple[str, ...]
    held: tuple[int, ...]
    held_operations: tuple[tuple[str, str], ...] = ()

    @classmethod
    def bind(cls, query, parts, roles, table, position, *, reading,
             operation=None, held_operations=None, resolved_reference=False):
        if (not parts or ''.join(parts.values()) != query or type(roles) is not dict
                or roles.keys() != parts.keys()):
            return None
        assignments = tuple(roles[key] for key in parts)
        if (any(role not in ('task', 'hold') for role in assignments)
                or assignments.count('task') != 1 or 'hold' not in assignments):
            return None
        task = next(text for key, text in parts.items() if roles[key] == 'task')
        if not task.strip():
            return None
        held_tools = {}
        if held_operations is not None:
            if (reading or not operation or type(held_operations) is not dict or not held_operations
                    or any(roles.get(key) != 'hold' or tool not in HOLDABLE_OPERATIONS or tool == operation
                           for key, tool in held_operations.items())):
                return None
            held_tools = held_operations
        held = []
        for key, part in parts.items():
            if roles[key] != 'hold':
                continue
            rows = literal_row_numbers(part, table.row_count)
            if not part.strip() or 0 in rows:
                return None
            if key in held_tools:
                # A tool-wide hold is independent of row numbering. Do not
                # reinterpret a simultaneous row exclusion as a tool-wide one.
                if rows:
                    return None
                continue
            # Unqualified holds cannot be narrowed to the proposed row.
            if not rows or not reading and position in rows:
                return None
            held.extend(rows)
        if not resolved_reference:
            active = literal_row_numbers(task, table.row_count)
            if active != [position] and not (reading and not active and set(held) == {position}):
                return None
        return cls(task.strip(), assignments, tuple(held),
                   tuple((key, held_tools[key]) for key in parts if key in held_tools))


@dataclass(frozen=True)
class ScopedRowRead:
    position: int
    table: TableOffer
    partition: RowPartition


def _prediction_segments(query, proposal):
    """Bind model-selected boundaries to a lossless refinement of the original text."""
    from itertools import accumulate
    from src.agent.planning.request_parsing import request_clauses
    from .measurement_scope import complete_spans

    if 'segments' not in proposal:
        return ()
    spans = proposal['segments']
    held = proposal.get('held_operations')
    if (type(spans) is not list or not 1 <= len(spans) <= 64
            or type(held) is not dict or len(held) != len(spans) - 1):
        raise ValueError
    # Model text can point into the message, never supply new text for the tool.
    quotes = [scope_span(query, item) for item in spans]
    complete_spans(query, quotes)
    starts = [query.index(quote) for quote in quotes]
    if starts != sorted(starts):
        raise ValueError
    # Punctuation and intact identifiers constrain the spans. Connector words
    # belong to the independently agreed spans, never to a fixed side.
    boundaries = set(accumulate(map(len, request_clauses(query, punctuation_only=True))))
    for start, text in zip(starts, quotes):
        if any(start < end < start + len(text) for end in boundaries):
            raise ValueError
        if (start and start not in boundaries and query[start - 1].isascii()
                and query[start].isascii() and not query[start - 1].isspace()):
            raise ValueError
    # Omit explicit spans only if the old compact record will reconstruct
    # exactly the same phrases, including the original punctuation.
    original = tuple(request_clauses(query))
    if len(original) == len(quotes) and all(q in part for q, part in zip(quotes, original)):
        return ()
    starts[0] = 0
    return tuple(query[left:right] for left, right in zip(starts, starts[1:] + [len(query)]))


@dataclass(frozen=True)
class RowPrediction:
    tool: str
    position: int
    table: TableOffer | None
    partition: RowPartition | None = None
    selector: tuple[str, str, tuple[int, ...] | str] | None = None
    supplied: str | None = None
    segments: tuple[str, ...] = ()

    @classmethod
    def from_input_quotes(cls, query, proposal, tools):
        """Map independently quoted permissions to source positions, never tool-supplied prose."""
        if (proposal.keys() != {'intent', 'tool', 'smiles', 'task', 'withheld'}
                or type(proposal['withheld']) is not list or len(proposal['withheld']) >= 64):
            raise ValueError
        task = scope_span(query, proposal['task'])
        # Only an explicit, unique verbatim task can grant work. A model
        # may withhold a whole side of it without recopying a conjunction.
        # Expand that reference *only* for holds, then use the same span,
        # operand and partition checks as for fully quoted requests.
        start = query.index(task)
        regions = {'before_task': query[:start], 'after_task': query[start + len(task):]}
        holds = {}
        for item in proposal['withheld']:
            if type(item) is not dict or type(item.get('operation')) is not str:
                raise ValueError
            if item.keys() == {'operation', 'region'} and type(item['region']) is str:
                quote = scope_span(query, regions.get(item['region']))
            elif item.keys() == {'operation', 'quote'}:
                quote = scope_span(query, item['quote'])
            else:
                raise ValueError
            if quote == task or quote in holds:
                raise ValueError
            holds[quote] = item['operation']
        # Only the server numbers the original phrases. bind_input verifies
        # full coverage, token boundaries, task identity and disjoint holds.
        parts = sorted([task, *holds], key=query.index)
        return cls.bind_input(query, dict(
            intent=proposal['intent'], tool=proposal['tool'], smiles=proposal['smiles'],
            segments=parts, task=f'part_{parts.index(task)+1}',
            held_operations={f'part_{i}': holds[part] for i, part in enumerate(parts, 1) if part != task},
        ), tools)

    @classmethod
    def bind_input(cls, query, proposal, tools):
        """Validate a self-contained input row after Pi has assigned every part."""
        from src.agent.planning.request_parsing import request_clauses
        from src.agent.tools.base_tool import BaseMolecularTool
        from src.agent.tools.molecular_input import MolecularInputMissing, parse_molecular_inputs
        from src.system.molecular_input_parser import prose_sentence_periods

        segments = _prediction_segments(query, proposal)
        if (set(proposal) - {'segments'} != {'intent', 'tool', 'task', 'smiles', 'held_operations'}
                or proposal['intent'] != 'input_prediction' or type(proposal['tool']) is not str
                or proposal['tool'] not in tools):
            raise ValueError
        tool, key = proposal['tool'], proposal['task']
        smiles, holds = proposal['smiles'], proposal['held_operations']
        parts = {f'part_{i}': text for i, text in enumerate(segments or request_clauses(query), 1)}
        if (not 1 <= len(parts) <= 64 or ''.join(parts.values()) != query or type(key) is not str
                or key not in parts or type(holds) is not dict or holds.keys() != parts.keys() - {key}
                or type(smiles) is not str or not smiles or not all(part.strip() for part in parts.values())):
            raise ValueError
        task = parts[key].strip()
        parser = BaseMolecularTool('reviewed-input', '')

        def structures(text):
            text = prose_sentence_periods(text, parser.validate_smiles)
            return parse_molecular_inputs(text, parser, question=True)

        if tool == 'activity_predictor':
            from src.agent.tools.activity_input import activity_structure_values, requested_activity_targets
            # At review time the proposal can name only a molecule. Do not
            # interpret a preposition as authority to select a target.
            targets = requested_activity_targets(task)
            if not targets or activity_structure_values(task, parser, target_present=True) != [smiles]:
                raise ValueError
            active, = structures('SMILES: ' + smiles)
        else:
            active, = structures(task)
        if active.smiles != smiles or smiles not in task:
            raise ValueError
        # A different tool can be held back globally. A hold scoped to other
        # inputs must name them explicitly, including equivalent structures.
        for part, operation in holds.items():
            if operation not in (*HOLDABLE_OPERATIONS, 'input') or operation == tool:
                raise ValueError
            try:
                other = structures(parts[part])
            except MolecularInputMissing:
                other = ()
            if operation == 'input' and (not other or any(
                    x.canonical_smiles == active.canonical_smiles for x in other)):
                raise ValueError
        partition = RowPartition(task, tuple('task' if k == key else 'hold' for k in parts), (),
                                 tuple((k, holds[k]) for k in parts if k in holds))
        return cls(tool, 1, None, partition, supplied=smiles, segments=segments)

    @classmethod
    def bind(cls, query, proposal, table, tools, parts):
        """A model can name a row, or a criterion, but never supply the winning structure."""
        tool = proposal.get('tool')
        if (not table or proposal.get('batch') != 'current' or tool not in tools
                or proposal.get('intent') != 'row_prediction'):
            raise ValueError
        rest = proposal.keys() - {'intent', 'batch', 'tool'}
        roles = proposal.get('row_roles')
        segments = _prediction_segments(query, proposal)
        if 'segments' in rest:
            if not roles or not parts or ''.join(parts.values()) != query:
                raise ValueError
            if segments:
                parts = {f'part_{i}': text for i, text in enumerate(segments, 1)}
            rest.remove('segments')
        if 'row_roles' in rest:
            if type(roles) is not dict or not parts or roles.keys() != parts.keys():
                raise ValueError
            task_key, = (k for k in parts if roles[k] == 'task')
            active = parts[task_key]
            if 'held_operations' in rest and type(proposal['held_operations']) is not dict:
                raise ValueError
            rest -= {'row_roles', 'held_operations'}
        else:
            active = query

        selector = None
        if rest == {'reference'}:
            ref = proposal['reference']
            if type(ref) is not dict:
                raise ValueError
            if roles and ref.keys() == {'basis', 'ranks'}:
                ref = dict(ref, part=task_key)
            if ref.keys() == {'part', 'basis', 'ranks'}:
                # Use the original source bytes. The model need not reproduce
                # a phrase, change inflections or guess an offset.
                part = ref['part']
                if (not parts or type(part) is not str or part not in parts
                        or ''.join(parts.values()) != query or roles and part != task_key):
                    raise ValueError
                ref = dict(quote=scope_span(query, parts[part]), basis=ref['basis'], ranks=ref['ranks'])
            token = scope_span(query, ref.get('quote'))
            numbers = literal_row_numbers(token, table.row_count)
            if token != ref['quote'] or token not in active or literal_row_numbers(active, table.row_count) != numbers:
                raise ValueError
            chosen, selector = table.bind_reference(ref, token, numbers)
            position, = chosen
        elif rest == {'position'}:
            position = proposal['position']
            if (table.printed_order or type(position) is not int or not 1 <= position <= table.row_count
                    or literal_row_numbers(active, table.row_count) != [position]):
                raise ValueError
        else:
            raise ValueError

        partition = None
        if roles:
            partition = RowPartition.bind(query, parts, roles, table, position, reading=False,
                operation=tool, held_operations=proposal.get('held_operations'), resolved_reference=bool(selector))
            if partition is None:
                raise ValueError
        return cls(tool, position, table, partition, selector, segments=segments)

    def authority(self, original):
        """Keep provenance private. Only a single verified row can become an operand."""
        split = {'segments': list(self.segments)} if self.segments else {}
        if self.table is None:
            if not self.supplied or not self.partition or self.position != 1 or self.selector:
                raise ValueError
            return dict(original=original, source='message', tool=self.tool, position=1, row_count=1,
                        smiles=self.supplied, task=f'part_{self.partition.roles.index("task") + 1}',
                        held_operations=dict(self.partition.held_operations), **split)
        if len(self.table.structures) != self.table.row_count or self.supplied is not None:
            raise ValueError
        proof = dict(original=original, tool=self.tool, position=self.position,
                     row_count=self.table.row_count, evidence_digest=self.table.evidence_digest,
                     smiles=self.table.structures[self.position - 1], **split)
        if self.partition:
            proof['roles'] = list(self.partition.roles)
            proof['held'] = list(self.partition.held)
            if self.partition.held_operations:
                proof['held_operations'] = dict(self.partition.held_operations)
        if self.selector:
            quote, basis, ranks = self.selector
            proof['reference'] = dict(quote=quote, basis=basis,
                                      ranks=list(ranks) if isinstance(ranks, tuple) else ranks)
            if self.table.printed_order:
                proof['printed_order'] = list(self.table.printed_order)
            if basis not in ('display', 'original'):
                proof['column'] = list(dict(self.table.raw_columns)[basis])
            if ranks == 'selected':
                proof['selected_position'] = self.table.selected_position
        return proof


def authorized_row_task(selected, proof):
    """Rebuild the same operand from the server's sealed facts on each admission and replay."""
    from src.agent.planning.request_parsing import request_clauses

    if type(proof) is not dict or type(selected) is not dict:
        raise ValueError
    count, position = proof.get('row_count'), proof.get('position')
    if proof.get('source') == 'message':
        original = proof.get('original')
        if (type(original) is not str or type(count) is not int or type(position) is not int
                or type(selected.get('row_count')) is not int):
            raise ValueError
        proposed = {k: proof.get(k) for k in ('tool', 'smiles', 'task', 'held_operations')}
        if 'segments' in proof:
            proposed['segments'] = proof['segments']
        row = RowPrediction.bind_input(original, dict(intent='input_prediction', **proposed),
                                       ('activity_predictor', 'reverse_target_predictor', 'admet_predictor'))
        if (row.authority(original) != proof
                or selected != dict(tool=row.tool, row_count=1, rows={'1': row.supplied}, smiles=[row.supplied])):
            raise ValueError
        task = row.partition.task
        if row.tool == 'activity_predictor':
            from src.agent.tools.activity_input import parse_activity_input
            from src.agent.tools.base_tool import BaseMolecularTool
            # The complete authorized task must prove both operands at
            # admission and on replay. Never take a target from a held phrase.
            text, values, target = parse_activity_input(task, BaseMolecularTool('reviewed-input', ''))
            if text != task or not target or values != [row.supplied]:
                raise ValueError
        return task
    original, digest = proof.get('original'), proof.get('evidence_digest')
    tool, smiles = proof.get('tool'), proof.get('smiles')
    if (type(count) is not int or not 2 <= count <= 16
            or type(position) is not int or not 1 <= position <= count
            or type(original) is not str or not original.strip()
            or type(digest) is not str or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest)
            or type(tool) is not str or type(smiles) is not str or type(selected.get('row_count')) is not int
            or selected != dict(tool=tool, row_count=count, rows={str(position): smiles}, smiles=[smiles])):
        raise ValueError
    keys = {'tool', 'position', 'row_count', 'original', 'evidence_digest', 'smiles'}
    proposal = dict(intent='row_prediction', batch='current', tool=tool, position=position)
    parts = {}
    fields = columns = order = ()
    if 'roles' in proof:
        keys.update(('roles', 'held'))
        clauses = request_clauses(original)
        if 'segments' in proof:
            keys.add('segments')
            clauses = proof['segments']
            if type(clauses) is not list or not all(type(item) is str for item in clauses):
                raise ValueError
            proposal['segments'] = clauses
        roles, held = proof['roles'], proof.get('held')
        if (type(roles) is not list or len(roles) != len(clauses) or not 2 <= len(roles) <= 64
                or roles.count('task') != 1 or any(r not in ('task', 'hold') for r in roles)
                or type(held) is not list or not (held or proof.get('held_operations'))
                or any(type(i) is not int or not 1 <= i <= count or i == position for i in held)
                or ''.join(clauses) != original):
            raise ValueError
        parts = {f'part_{i}': text for i, text in enumerate(clauses, 1)}
        proposal['row_roles'] = dict(zip(parts, roles))
        if 'held_operations' in proof:
            keys.add('held_operations')
            proposal['held_operations'] = proof['held_operations']
    if 'reference' in proof:
        keys.add('reference')
        ref = proof['reference']
        if (type(ref) is not dict or ref.keys() != {'quote', 'basis', 'ranks'}
                or type(ref['basis']) is not str or scope_span(original, ref['quote']) != ref['quote']):
            raise ValueError
        basis, ranks = ref['basis'], ref['ranks']
        order = proof.get('printed_order')
        if order is not None:
            keys.add('printed_order')
            if (type(order) is not list or any(type(i) is not int for i in order)
                    or sorted(order) != list(range(1, count + 1))):
                raise ValueError
        if ranks == 'selected':
            keys.add('selected_position')
        del proposal['position']
        proposal['reference'] = ref
        if basis not in ('display', 'original'):
            keys.add('column')
            values = proof.get('column')
            if (basis not in ('molecular_weight', *get_args(Metric)) or type(values) is not list
                    or len(values) != count or any(type(v) not in (int, float) or not math.isfinite(v) for v in values)):
                raise ValueError
            fields, columns = (basis,), ((basis, tuple(values)),)
    if proof.keys() != keys:
        raise ValueError
    source = TableOffer(count, (), digest, fields, proof.get('selected_position'), None,
                        columns, tuple(order or ()))
    rebound = RowPrediction.bind(original, proposal, source, (tool,), parts)
    if rebound.position != position or list(rebound.segments) != proof.get('segments', []):
        raise ValueError
    if rebound.partition:
        if list(rebound.partition.held) != proof['held']:
            raise ValueError
        return rebound.partition.task
    return original
