"""Ordered views over independently calculated, server-owned RDKit descriptor rows."""
from src.agent.evidence import EvidenceLedger


def row_sources(facts, *, owner, trace, evidence_id, provenance):
    """Record physical positions while the verified response is still in input order."""
    from rdkit import rdBase
    return [dict(session_id=owner, trace_id=trace, evidence_id=evidence_id, position=i,
                 tool_version=provenance['tool_version'], backend_version=rdBase.rdkitVersion,
                 input_digest=provenance['input_digest'], output_digest=provenance['output_digest'],
                 fact_digest=EvidenceLedger.output_digest(fact)) for i, fact in enumerate(facts, 1)]


def current_rows(record, owner, version):
    """Keep every valid position until the caller chooses a per-SMILES lookup."""
    from rdkit import rdBase
    facts, sources = record['facts'], record.get('row_sources', ())
    if not owner or not sources or len(facts) != len(sources):
        return []
    return [(fact['smiles'], (fact, source)) for fact, source in zip(facts, sources)
            if source['session_id'] == owner and source['tool_version'] == version
            and source['backend_version'] == rdBase.rdkitVersion
            and source['fact_digest'] == EvidenceLedger.output_digest(fact)]


def table_identity(table):
    """A displayed view has an identity even when it spans physical receipts."""
    return table.get('view_id') or table.get('evidence_id')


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
