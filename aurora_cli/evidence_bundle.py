"""Portable verification of a JSON deliverable against retained observations."""
from __future__ import annotations

import hashlib
import json
import math
import re

from .json_evidence import compare_evidence, equal, pointer, strict_json_text, validate_bindings

SCHEMA = 'jobia.json-evidence-bundle.v1'
MAX_BYTES = 8 * 1024 * 1024


def read_text(path, limit=MAX_BYTES):
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Fichier de preuves trop volumineux')
    return data.decode('utf-8')


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def execution_record(state, *, local):
    """Retain the actual observation and its distinct timing boundary."""
    if state.get('status') != 'completed':
        raise ValueError('La mission doit être terminée pour joindre son relevé')
    request = state.get('request')
    if not isinstance(request, str):
        raise ValueError('Demande de mission indisponible')
    seconds = state.get('attempt_elapsed_seconds' if local else 'elapsed_seconds')
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError('Durée enregistrée indisponible')
    record = {
        'duration_seconds': seconds,
        'duration_scope': 'local_attempt' if local else 'remote_admission_to_completion',
        'request_sha256': _digest(request.encode('utf-8')),
        'reported_model': state.get('model') or None,
        'context_tokens': state.get('context_tokens'),
    }
    _validate_execution(record)
    return record


def _validate_execution(record):
    if not isinstance(record, dict) or set(record) != {
        'duration_seconds', 'duration_scope', 'request_sha256', 'reported_model', 'context_tokens',
    }:
        raise ValueError('Relevé d’exécution invalide')
    seconds, model, tokens = (record[key] for key in ('duration_seconds', 'reported_model', 'context_tokens'))
    digest = record['request_sha256']
    if (type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0
            or record['duration_scope'] not in ('local_attempt', 'remote_admission_to_completion')
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)
            or (model is not None and not isinstance(model, str))
            or (tokens is not None and (type(tokens) is not int or tokens <= 0))):
        raise ValueError('Valeurs du relevé d’exécution invalides')


def build_bundle(mission_id, artifact, spec, load_receipt, *, execution=None):
    if not isinstance(spec, dict) or set(spec) - {'bindings', 'expressions'}:
        raise ValueError('Le contrat attend bindings et, si nécessaire, expressions')
    bindings = spec.get('bindings')
    validate_bindings(bindings)
    value = strict_json_text(artifact, max_chars=MAX_BYTES)
    receipts = {}
    for binding in bindings:
        receipt_id = binding['evidence_id']
        if receipt_id not in receipts:
            receipts[receipt_id] = load_receipt(receipt_id)
    expressions = spec.get('expressions', [])
    proof = dict(mission_id=mission_id, artifact=artifact, artifact_sha256=_digest(artifact.encode('utf-8')),
                 receipts=receipts, bindings=bindings, expressions=expressions)
    if execution is not None:
        _validate_execution(execution)
        proof['execution'] = execution
    bundle = dict(schema=SCHEMA, proof=proof, proof_sha256=_digest(_canonical(proof)))
    if len(_canonical(bundle)) > MAX_BYTES:
        raise ValueError('Dossier de preuves trop volumineux')
    _verify_bindings(proof, value)
    return bundle


def _verify_bindings(proof, value):
    receipts = proof['receipts']
    if not isinstance(receipts, dict) or any(
        not isinstance(receipt, dict) or receipt.get('id') != receipt_id
        for receipt_id, receipt in receipts.items()
    ):
        raise ValueError('Identité du reçu incohérente')
    report = compare_evidence(value, proof['bindings'], receipts, proof['expressions'])
    if not report['passed']:
        raise ValueError('Le livrable ne satisfait pas les preuves ou expressions demandées')
    return report


def verify_bundle(bundle, artifact=None):
    if not isinstance(bundle, dict) or bundle.get('schema') != SCHEMA or not isinstance(bundle.get('proof'), dict):
        raise ValueError('Format de dossier de preuves inconnu')
    proof = bundle['proof']
    if set(proof) - {'execution'} != {'mission_id', 'artifact', 'artifact_sha256', 'receipts', 'bindings', 'expressions'}:
        raise ValueError('Champs de preuve manquants ou inconnus')
    if bundle.get('proof_sha256') != _digest(_canonical(proof)):
        raise ValueError('Empreinte du dossier de preuves incorrecte')
    if 'execution' in proof:
        _validate_execution(proof['execution'])
    text = proof['artifact']
    if not isinstance(text, str) or proof['artifact_sha256'] != _digest(text.encode('utf-8')):
        raise ValueError('Empreinte du livrable embarqué incorrecte')
    if artifact is not None and _digest(artifact.encode('utf-8')) != proof['artifact_sha256']:
        raise ValueError('Le fichier fourni diffère du livrable archivé')
    report = _verify_bindings(proof, strict_json_text(text, max_chars=MAX_BYTES))
    return {**report, 'mission_id': proof['mission_id'], 'artifact_sha256': proof['artifact_sha256'],
            'external_artifact_checked': artifact is not None,
            'authenticity': 'not_authenticated'}


def compare_bundles(local, remote):
    """Compare explicitly paired recorded results after re-verifying both proofs."""
    left, right = (verify_bundle(bundle) for bundle in (local, remote))
    local_id, remote_id = left['mission_id'], right['mission_id']
    if (not isinstance(local_id, str) or not local_id.startswith('loc_')
            or not isinstance(remote_id, str) or not remote_id.startswith('mis_')):
        raise ValueError('Le premier dossier doit être local et le second distant')

    def contract(report, proof):
        return (
            sorted((item['path'], item['relation']) for item in report['bindings']),
            sorted(proof['expressions']),
        )

    same_contract = contract(left, local['proof']) == contract(right, remote['proof'])
    local_json, remote_json = (strict_json_text(bundle['proof']['artifact'], max_chars=MAX_BYTES)
                               for bundle in (local, remote))
    common_paths = sorted({item['path'] for item in left['bindings']} &
                          {item['path'] for item in right['bindings']})
    local_run, remote_run = (bundle['proof'].get('execution') for bundle in (local, remote))
    for run, scope in ((local_run, 'local_attempt'), (remote_run, 'remote_admission_to_completion')):
        if run is not None and run['duration_scope'] != scope:
            raise ValueError('Périmètre de durée incompatible avec le parcours')
    same_request = (local_run['request_sha256'] == remote_run['request_sha256']
                    if local_run and remote_run else None)
    return {
        'schema': 'jobia.mission-comparison.v1',
        'local_mission_id': local_id,
        'remote_mission_id': remote_id,
        'comparable': same_contract and same_request is not False,
        'same_contract': same_contract,
        'same_json': equal(local_json, remote_json),
        'same_bytes': left['artifact_sha256'] == right['artifact_sha256'],
        'differing_verified_paths': [path for path in common_paths
                                     if not equal(pointer(local_json, path), pointer(remote_json, path))],
        'local_artifact_sha256': left['artifact_sha256'],
        'remote_artifact_sha256': right['artifact_sha256'],
        'scope': 'Comparison of verified retained JSON and declared saved-field contracts',
        'authenticity': 'not_authenticated',
        'execution_latency_measured': False,
        'durations_comparable': False,
        'execution_records': {'local': local_run, 'remote': remote_run},
        'same_request': same_request,
    }
