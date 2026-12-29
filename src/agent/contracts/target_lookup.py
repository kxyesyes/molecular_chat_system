"""Bind model-reviewed protein roles to complete literals, never to search prose."""
import re

from src.target_identifiers import MAX_TARGET_LOOKUPS, TARGET_PATTERN, canonical_target_identifier
from src.target_search.exact_pdb import normalize_pdb_id
from src.target_search.remote_clients import _UNIPROT_ACCESSION_RE, _is_uniprot_accession


# Only identifier syntax. Operations, exclusions and grouping come from the two reviews.
_TOKEN = re.compile(r'[a-zA-Z0-9_]+(?:[./-][a-zA-Z0-9_-]+)*')
_SYMBOL = re.compile(r'[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*')
_PDB = re.compile(r'[0-9][A-Za-z0-9]{3}')
_LABEL = re.compile(r'(?<![A-Za-z0-9_-])(UniProt(?:\s+accession)?|PDB)(?:\s+ID)?\s*[:：=]\s*', re.I)


def _identifiers(text):
    """Account for original spellings and positions, including unregistered symbols."""
    positions = {m.start(): m[0] for m in TARGET_PATTERN.finditer(text)}
    structures = []
    for m in _TOKEN.finditer(text):
        token = m[0]
        if token.upper() in ('PDB', 'ID', 'UNIPROT'):
            continue
        if _PDB.fullmatch(token) and not token.isdigit():
            structures.append(token)
        elif _UNIPROT_ACCESSION_RE.search(token.upper()):
            if not _is_uniprot_accession(token.upper()):
                raise ValueError('incomplete_accession')
            positions[m.start()] = token
        elif len(token) > 1 and _SYMBOL.fullmatch(token):
            positions[m.start()] = token
    for label in _LABEL.finditer(text):
        value = _TOKEN.match(text, label.end())
        if not value or not (value[0] in structures if label[1].upper() == 'PDB'
                             else _is_uniprot_accession(value[0].upper())):
            raise ValueError('invalid_identifier')
    return list(dict.fromkeys(positions[p] for p in sorted(positions))), structures


def structure_offer(query):
    """A single named protein and a complete labelled PDB ID are potential inputs only."""
    from src.target_search.exact_pdb import has_pdb_constraint, requested_pdb_id

    if not has_pdb_constraint(query):
        return None
    try:
        pdb_id = requested_pdb_id(query)
        names, structures = _identifiers(query)
    except ValueError:
        return None
    if (len(names) == len(structures) == 1 and canonical_target_identifier(names[0])
            and structures[0].upper() == pdb_id):
        return dict(gene_symbol=canonical_target_identifier(names[0]), pdb_id=pdb_id)


def checked_structure_input(query, identifier, fields, scope):
    """Rebuild the exact structured input before sealing a Web lookup."""
    if (not isinstance(fields, list) or not all(isinstance(k, str) for k in fields)
            or not {'structures', 'experimental'}.intersection(fields) or len(fields) != len(set(fields))
            or identifier != structure_offer(query)):
        raise ValueError('invalid_structure_view')
    names, structures = _identifiers(query)
    lookup = dict(subjects=[dict(gene=names[0], role='lookup')], pdb_id=structures[0],
                  fields=[k for k in fields if k not in ('preparation', 'readiness')])
    if scope:
        if not isinstance(scope, dict) or scope.keys() - {'species_ref', 'species_context'}:
            raise ValueError('invalid_structure_scope')
        lookup.update(scope)
    return bind_target_lookup(query, lookup)['query']


def checked_named_selection(query, fields, scope, proof):
    """Rebuild an active subset from both readings of the entire named list."""
    from src.agent.scientific_session.web_requirements import valid_target_batch_fields

    if (not isinstance(proof, dict) or proof.keys() != {'subjects', 'review'}
            or not isinstance(proof['subjects'], list) or not 2 <= len(proof['subjects']) <= MAX_TARGET_LOOKUPS
            or scope is not None and (not isinstance(scope, dict)
                or scope.keys() - {'species_ref', 'species_context'})
            or not valid_target_batch_fields(fields)):
        raise ValueError('invalid_subject_roles')
    roles = {}
    for i, row in enumerate(proof['subjects'], 1):
        if (not isinstance(row, dict) or row.keys() != {'gene', 'role'}
                or not isinstance(row['gene'], str) or not canonical_target_identifier(row['gene'])):
            raise ValueError('unbound_subject')
        roles[f'target:{i}'] = row['role']
    active = [slot for slot, role in roles.items() if role == 'lookup']
    review = proof['review']
    if (not isinstance(review, dict) or review.keys() != {'subject_ids', 'roles', 'fields'}
            or not active or review['subject_ids'] != active or review['roles'] != roles
            or not valid_target_batch_fields(review['fields']) or set(review['fields']) != set(fields)):
        raise ValueError('inconsistent_subject_roles')
    # Revalidate all identifiers, aliases and species clauses against the original.
    result = bind_target_lookup(query, dict(subjects=proof['subjects'], fields=fields, **(scope or {})))
    names = result['query']
    return (names[0] if len(names) == 1 else names), result.get('organism')


def bind_target_lookup(query, lookup):
    from src.agent.scientific_session.web_requirements import valid_target_batch_fields
    from src.agent.tools.activity_input import reviewed_target_species

    if (not isinstance(lookup, dict)
            or lookup.keys() - {'subjects', 'fields', 'pdb_id', 'species_ref', 'species_context'}
            or not valid_target_batch_fields(lookup.get('fields'))
            or not isinstance(lookup.get('subjects'), list)):
        raise ValueError('invalid_lookup')
    literals, structures = _identifiers(query)
    if structures != ([lookup['pdb_id']] if 'pdb_id' in lookup else []):
        raise ValueError('pdb_mismatch')
    fields = lookup['fields']
    keys, names, accessions, seen = [], {}, [], set()
    roles = {}
    for row in lookup['subjects']:
        if (not isinstance(row, dict) or row.keys() - {'role', 'gene', 'accession'}
                or row.get('role') not in ('lookup', 'background', 'excluded')):
            raise ValueError('unbound_subject')
        refs = [row[k] for k in ('gene', 'accession') if k in row]
        if (not refs or not all(isinstance(s, str) and s for s in refs)
                or sorted(literals[:len(refs)]) != sorted(refs)):
            raise ValueError('unbound_subject')
        del literals[:len(refs)]
        roles.update(dict.fromkeys(refs, row['role']))
        gene, accession = None, None
        if 'gene' in row:
            symbol = row['gene']
            gene = canonical_target_identifier(symbol) or symbol
            if not _SYMBOL.fullmatch(gene) or _is_uniprot_accession(gene):
                raise ValueError('invalid_gene')
        if 'accession' in row:
            accession = row['accession'].upper()
            if not _is_uniprot_accession(accession):
                raise ValueError('invalid_accession')
            accessions.append(accession)
        if seen.intersection((gene, accession)):
            raise ValueError('ambiguous_identity')
        seen.update(ref.upper() for ref in (gene, accession) if ref)
        if row['role'] == 'lookup':
            key = accession or gene
            keys.append(key)
            if gene:
                names[key] = gene
    if literals or not 1 <= len(keys) <= MAX_TARGET_LOOKUPS:
        raise ValueError('incomplete_lookup')
    scope = {k: lookup[k] for k in ('species_ref', 'species_context') if k in lookup}
    species, _ = reviewed_target_species(query, accessions, scope, subject_roles=roles)
    payload = dict(query=keys, include_function='function' in fields,
                   include_structures=bool({'structures', 'experimental'}.intersection(fields)))
    if species:
        payload['organism'] = {'human': 'Homo sapiens', 'mouse': 'Mus musculus'}[species]
    if names:
        payload['expected_genes'] = names
    if structures:
        # A global structure ID must not migrate from an excluded protein.
        if len(lookup['subjects']) != 1 or not payload['include_structures']:
            raise ValueError('ambiguous_pdb')
        key = keys[0]
        field = 'uniprot_id' if key in accessions else 'gene_symbol'
        payload['query'] = {field: key, 'pdb_id': normalize_pdb_id(structures[0])}
    return payload
