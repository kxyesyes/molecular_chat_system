"""Ordered views over independently calculated, server-owned RDKit descriptor rows."""
from src.agent.evidence import EvidenceLedger


def row_sources(facts, *, owner, trace, evidence_id, provenance):
    """Record physical positions while the verified response is still in input order."""
    from rdkit import rdBase
    return [dict(session_id=owner, trace_id=trace, evidence_id=evidence_id, position=i,
                 tool_version=provenance['tool_version'], backend_version=rdBase.rdkitVersion,
                 input_digest=provenance['input_digest'], output_digest=provenance['output_digest'],
                 fact_digest=EvidenceLedger.output_digest(fact)) for i, fact in enumerate(facts, 1)]


def _current_row(fact, source, owner, version):
    from rdkit import rdBase
    return (isinstance(source, dict) and source.get('session_id') == owner
            and source.get('tool_version') == version and source.get('backend_version') == rdBase.rdkitVersion
            and source.get('fact_digest') == EvidenceLedger.output_digest(fact))


def current_rows(record, owner, version):
    """Keep every valid position until the caller chooses a per-SMILES lookup."""
    facts, sources = record['facts'], record.get('row_sources', ())
    if not owner or not sources or len(facts) != len(sources):
        return []
    return [(fact['smiles'], (fact, source)) for fact, source in zip(facts, sources)
            if _current_row(fact, source, owner, version)]


def table_identity(table):
    """A displayed view has an identity even when it spans physical receipts."""
    return table.get('view_id') or table.get('evidence_id')


def descriptor_completion_subject(context, position, owner):
    """Use only an authenticated, unambiguous row. Never borrow the prior selection."""
    from .property_comparison import descriptor_matches
    batch = context.get('batch_property_evidence')
    if not batch:
        return context['property_evidence']['canonical_smiles'] if position == 1 else None
    rows = batch['rows']
    if not 1 <= position <= len(rows) or batch.get('session_id') != owner or not table_identity(batch):
        return None
    order = [row['smiles'] for row in rows]
    smiles = order[position - 1]
    if descriptor_matches(smiles, order) != [position]:
        return None
    if 'row_sources' in batch:
        sources = batch['row_sources']
        if not sources or len(sources) != len(rows):
            return None
        source = sources[position - 1]
        if (not _current_row(rows[position - 1], source, owner, batch.get('tool_version'))
                or not source.get('trace_id') or not source.get('evidence_id')):
            return None
    return smiles


def completed_property_evidence(context, position):
    """Resolve one verified follow-up without changing the original table or its row sources."""
    from .property_comparison import descriptor_matches
    batch = context.get('batch_property_evidence')
    if not batch or not batch.get('superseded_by_single'):
        return None
    order = [row['smiles'] for row in batch['rows']]
    # Older turns kept only the most recent single result.
    current = batch.get('completed_rows', {}).get(str(position)) or context.get('property_evidence')
    if (not current or current.get('session_id') != batch['session_id']
            or not current.get('trace_id') or not current.get('evidence_id')
            or descriptor_matches(current.get('canonical_smiles'), order) != [position]):
        return None
    if 'row_sources' in current:
        sources = current['row_sources']
        if not sources or len(sources) != 1 or not current.get('descriptor_row'):
            return None
        source, = sources
        if (not _current_row(current['descriptor_row'], source, batch['session_id'], current.get('tool_version'))
                or any(source.get(key) != current[key] for key in ('trace_id', 'evidence_id'))):
            return None
    return current


def selected_property_evidence(batch, position):
    """Project a displayed row with the identifiers of its original physical receipt."""
    from rdkit import Chem
    row = batch['rows'][position - 1]
    source = batch['row_sources'][position - 1] if batch.get('row_sources') else batch
    single = {key: source[key] for key in ('session_id', 'trace_id', 'evidence_id')}
    single.update(row, canonical_smiles=Chem.CanonSmiles(row['smiles']))
    if batch.get('row_sources'):
        single.update(descriptor_row=row, row_sources=[source], tool_version=batch['tool_version'])
    return single


def table_record(record, owner, trace):
    table = dict(session_id=owner, rows=record['facts'], tool_version=record['tool_version'])
    if 'row_sources' in record:
        table['row_sources'] = record['row_sources']
    if record.get('view_id'):
        return dict(table, trace_id=trace, view_id=record['view_id'])
    return dict(table, trace_id=record.get('source_trace_id', trace),
                evidence_id=record.get('source_evidence_id') or record['id'])
