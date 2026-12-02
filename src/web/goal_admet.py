"""The ADMET-AI observations that a read-only homepage goal can use."""

from src.admet.predictor import ADMETPredictor
from src.agent.evidence import EvidenceLedger


def current_source(rows, backend):
    """An old prediction still belongs to this loaded model and endpoint schema."""
    if backend is None or not rows:
        return False
    expected = {'model_version': getattr(backend, 'version', None), 'weights_id': getattr(backend, 'weights_id', None),
                'data_version': getattr(backend, 'data_version', None)}
    return all(expected.values()) and all(
        all(row['admet'].get(key) == value for key, value in expected.items()) for row in rows)


def checked_prediction(result, smiles, backend):
    """The typed adapter has validated each endpoint. Bind these rows to this call."""
    provenance = result.provenance
    if (not provenance or provenance.model_name != 'ADMET-AI'
            or provenance.input_digest != EvidenceLedger.output_digest(smiles)
            or provenance.output_digest != EvidenceLedger.output_digest(result.data)
            or not all(row.get('status') == 'succeeded' for row in result.data)):
        return []
    try:
        ADMETPredictor._validate_batch_rows(result.data, smiles, [
            f'molecule-{i:03d}' for i in range(1, len(smiles) + 1)], backend=backend)
    except ValueError:
        return []
    if not current_source(result.data, backend) or provenance.model_version != backend.version:
        return []
    lineage = ADMETPredictor._lineage_metadata(result.data, result.data, backend=backend)
    if result.evidence != lineage['evidence'] or any(result.quality.get(key) != value
            for key, value in lineage['quality'].items()):
        return []
    facts = []
    for row in result.data:
        admet = row['admet']
        public = {key: admet[key] for key in (
            'prediction_method', 'model_name', 'model_version', 'weights_id', 'data_version',
            'risk_count', 'total_endpoints', 'risk_threshold', 'risk_endpoint_ids')}
        public['endpoints'] = {
            name: {key: entry[key] for key in ('unit', 'value', 'source', 'task_type', 'category', 'validity') if key in entry}
            for name, entry in admet['endpoints'].items()}
        facts.append({'smiles': row['smiles'], 'admet': public})
    return facts
