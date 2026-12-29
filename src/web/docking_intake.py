"""Select a fresh docking request in the ordinary Pi scope read, then bind its inputs."""
from dataclasses import dataclass

from src.agent.contracts.displayed_row import ordinal_number
from .docking_batch_request import (_PDB, _ROW_NUMBER, _SEPARATOR, _candidate_rows,
                                    _confirmed_candidates, _previous_pdb)
from .docking_preflight import LigandPreflight, _validated_batch, quoted_list
from .docking_request import assess_docking_request_text


DOCKING_GUIDE = (
    ' The docking context shows sources only. For a new ligand check or confirmation form use '
    '{"intent":"docking","operation":"inspect","source":"inline","ligands":"<exact '
    'list>","pdb":"<explicit ID or empty>"}. Copy all entries, names, errors and separators without '
    'corrections or instructions. Use source cards only for explicitly referenced available cards. '
    'Quote the numbered list. For an explicit previous receptor reference give empty pdb and previous '
    'with that quote. Inspect only if requested, even when submission is withheld. Forms require '
    'permission: require_all or use_passed if failures are expressly excluded. For a single docking '
    'form use only {"intent":"docking","operation":"single"}. Never submit. Clarify mixed goals. '
    'Exclude discussion, examples and old results.')


@dataclass(frozen=True)
class DockingIntake:
    operation: str
    source: str = ''
    ligands: str = ''
    pdb: str = ''
    previous: str = ''

    @classmethod
    def parse(cls, decision):
        if decision == {'intent': 'docking', 'operation': 'single'}:
            return cls('single')
        if (decision.keys() - {'previous'} != {'intent', 'operation', 'source', 'ligands', 'pdb'}
                or not all(isinstance(value, str) for value in decision.values())
                or decision['operation'] not in ('inspect', 'require_all', 'use_passed')
                or decision['source'] not in ('inline', 'cards')
                or 'previous' in decision and (not decision['previous'].strip() or decision['pdb'])):
            return None
        return cls(decision['operation'], decision['source'], decision['ligands'],
                   decision['pdb'], decision.get('previous', ''))

    def bind(self, query, owner, envelope, references, structure, limit):
        if envelope.selection:
            raise ValueError('请确认使用选中的卡片还是消息中的配体。')
        if self.operation == 'single':
            assessment = assess_docking_request_text(query, enabled=True, enable_tools=True)
            if not assessment['assessed']:
                raise ValueError('请核对单配体的完整结构、受体和对接参数。')
            fields = assessment['inputs']
            return LigandPreflight(owner, fields.get('pdb_id', ''),
                                   (fields['smiles'],) if 'smiles' in fields else ())
        if self.source == 'cards':
            entries, pdbs = quoted_list(query, self, separator=_SEPARATOR)
            rest = _PDB.sub(' ', query.replace(self.ligands, ' ', 1))
            rows = [_ROW_NUMBER.fullmatch(s) for s in entries]
            if (len(rows) > limit or not all(rows) or _ROW_NUMBER.search(rest)
                    or any(c.isdigit() for c in rest)):
                raise ValueError('请核对所选集合中的完整编号和数量。')
            ordinals = [int(m[1]) if m[1] else ordinal_number(m[2]) for m in rows]
        else:
            entries, pdbs = quoted_list(query, self)
        if self.previous:
            if query.count(self.previous) != 1 or self.previous in self.ligands:
                raise ValueError('请确认所指的受体。')
            pdbs = {_previous_pdb(structure, references, owner)}
        if self.source == 'inline':
            return _validated_batch(owner, pdbs, entries, None, limit)
        candidates = _confirmed_candidates(envelope.reference, references, owner)
        rows = _candidate_rows(ordinals, candidates)
        return LigandPreflight(owner, next(iter(pdbs), ''), tuple(row['smiles'] for row in rows),
                               ordinals=tuple(row['ordinal'] for row in rows))
