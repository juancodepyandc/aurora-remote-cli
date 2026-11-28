"""Read-only, checkpoint-backed verification of a JOBIA 3D delivery.

Not an independent certification or a guarantee about unobserved surfaces.
Missing evidence is never promoted to a successful check.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil

from .glb_validation import inspect_glb


def _scoped_file(directory, relative):
    if not isinstance(relative, str) or not relative:
        raise ValueError('Chemin de preuve absent')
    path = (directory / relative).resolve()
    if not path.is_relative_to(directory.resolve()):
        raise ValueError('Preuve hors du dossier de travail')
    if not path.is_file():
        raise ValueError(f'Preuve absente : {path.name}')
    return path


def audit_delivery(asset: Path, *, proof_directory: Path | None = None) -> dict:
    from .pipeline import _digest, _visual_contract

    asset = asset.expanduser().resolve()
    checks = {}

    def check(name, action):
        try:
            detail = action()
            checks[name] = dict(status='passed', detail=detail)
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
            checks[name] = dict(status='failed', detail=str(exc))

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def structure():
        require(asset.suffix.casefold() == '.glb', 'Cette vérification concerne les fichiers GLB')
        return inspect_glb(asset, require_textures=True)

    check('structure_et_uv', structure)
    state = checkpoint = None
    candidates = ([proof_directory / 'job.json'] if proof_directory is not None
                  else sorted((asset.parent / '.jobia').glob('*/job.json')))
    for candidate in candidates:
        try:
            data = json.loads(_scoped_file(candidate.parent, candidate.name).read_text(encoding='utf-8'))
            delivered = data.get('delivered') or {}
            matches = (data.get('schema') == 'jobia.3d-delivery-proof.v1' if proof_directory is not None
                       else (asset.parent / delivered.get('filename', '')).resolve() == asset)
        except (OSError, ValueError, TypeError, AttributeError):
            # An unrelated interrupted/corrupt job does not invalidate this
            # asset's evidence. Without attribution it cannot certify it either.
            continue
        if matches:
            if checkpoint is not None:
                checks['checkpoint'] = dict(status='failed', detail='Plusieurs checkpoints revendiquent ce fichier')
            else:
                checkpoint, state = candidate, data
    if state is None or checks.get('checkpoint', {}).get('status') == 'failed':
        for name in ('integrite', 'reference', 'textures_decodees', 'rendus', 'controle_visuel'):
            checks[name] = dict(status='not_run', detail='Aucune preuve JOBIA attribuable à ce fichier')
    else:
        job_dir = checkpoint.parent
        delivered = state['delivered']
        measured = None

        def integrity():
            nonlocal measured
            require(state.get('status') == 'completed', 'Travail non terminé')
            require(_digest(asset) == delivered.get('sha256'), 'Fichier livré modifié')
            require(delivered.get('visual_contract') == _visual_contract(),
                    'Contrôles anciens : réévaluation nécessaire avec le code actuel')
            proof = _scoped_file(job_dir, delivered.get('visual_report'))
            require(_digest(proof) == delivered.get('visual_report_sha256'), 'Rapport de contrôle modifié')
            measured = json.loads(proof.read_text(encoding='utf-8'))
            require(measured.get('mesh_sha256') == delivered.get('sha256'),
                    'Rapport non lié au fichier livré')
            return {'asset_sha256': delivered['sha256'], 'report': str(proof)}

        check('integrite', integrity)
        if checks['integrite']['status'] != 'passed':
            for name in ('reference', 'textures_decodees', 'rendus', 'controle_visuel'):
                checks[name] = dict(status='not_run', detail='Intégrité des preuves non établie')
        else:
            def reference():
                accepted = state.get('accepted_reference') or {}
                path = _scoped_file(job_dir, accepted.get('filename'))
                require(_digest(path) == accepted.get('sha256') == measured.get('reference_sha256'),
                        'Référence de livraison modifiée ou différente')
                conditioning = _scoped_file(job_dir, measured.get('measured_reference'))
                require(_digest(conditioning) == measured.get('measured_reference_sha256'),
                        'Image de conditionnement modifiée')
                return {'source_sha256': accepted['sha256'], 'kind': accepted.get('kind', 'generated_reference')}

            def textures():
                info = measured.get('asset_validation') or {}
                materials = info.get('materials') or []
                require(info.get('pixels_decoded') is True and materials,
                        'Décodage des cartes PBR non établi')
                for material in materials:
                    maps = material.get('maps') or {}
                    require('base_colour' in maps, 'Texture couleur absente')
                    require(all(value.get('decoded') is True for value in maps.values()),
                            'Carte PBR non décodée')
                placement = measured.get('texture_placement') or {}
                require(placement.get('verdict') == 'placed', 'Placement des couleurs non accepté')
                return {'materials': materials, 'placement': placement,
                        'limit': 'Cartes connectées et décodées ; rendu de contrôle albédo, pas une mesure BRDF.'}

            def renders():
                require(measured.get('verdict') == 'plausible', 'Géométrie ou silhouette refusée')
                views, previews = measured.get('views') or [], measured.get('previews') or []
                require(len(views) >= 2 and len(views) == len(previews), 'Vues de contrôle incomplètes')
                hashes = measured.get('previews_sha256') or []
                require(len(hashes) == len(previews), 'Empreintes des rendus absentes')
                for filename, expected in zip(previews, hashes):
                    path = _scoped_file(job_dir, filename)
                    require(_digest(path) == expected, 'Rendu de contrôle modifié')
                return {'views': len(views), 'render_mode': measured.get('render_mode')}

            def semantic():
                review = measured.get('semantic_review') or {}
                verdict = review.get('verdict') or {}
                sheet = _scoped_file(job_dir, measured.get('contact_sheet'))
                require(_digest(sheet) == review.get('preview_sha256'), 'Planche de contrôle modifiée')
                observations = verdict.get('checks') or []
                require(review.get('status') == 'done' and verdict.get('match') is True
                        and verdict.get('issues') == [] and len(observations) >= 3
                        and all(c.get('passed') is True and c.get('evidence') for c in observations),
                        'Contrôle visuel absent, incomplet ou défavorable')
                inputs = verdict.get('review_input') or {}
                require(inputs.get('source_sha256') == review.get('preview_sha256')
                        and inputs.get('comparison_reference_sha256') == measured.get('reference_sha256'),
                        'Avis visuel non lié aux rendus et à la référence')
                return {'provider': review.get('provider'), 'observations': observations}

            for name, action in (('reference', reference), ('textures_decodees', textures),
                                 ('rendus', renders), ('controle_visuel', semantic)):
                check(name, action)
    return dict(asset=str(asset), checkpoint=str(checkpoint) if checkpoint else None,
                verified=all(c['status'] == 'passed' for c in checks.values()), checks=checks,
                scope='3d_recorded_delivery_checks',
                limits='Vérification locale des preuves conservées, pas une certification indépendante '
                       'ni une garantie de perfection. Aucun autre module n’est certifié par ce rapport.')


def export_delivery_proof(asset: Path, destination: Path) -> dict:
    """Copy only attributed proof files. The caller keeps the original GLB separately."""
    from .pipeline import _digest

    audit = audit_delivery(asset)
    if not audit['verified']:
        raise ValueError('Contrôles d’origine incomplets : export des preuves refusé')
    checkpoint = Path(audit['checkpoint'])
    source = checkpoint.parent
    state = json.loads(checkpoint.read_text(encoding='utf-8'))
    delivered = state['delivered']
    report_path = _scoped_file(source, delivered['visual_report'])
    report_bytes = report_path.read_bytes()
    if hashlib.sha256(report_bytes).hexdigest() != delivered['visual_report_sha256']:
        raise ValueError('Le rapport d’origine a changé pendant l’export')
    measured = json.loads(report_bytes)
    accepted = state['accepted_reference']
    destination.mkdir()
    try:
        def copy_proof(raw, label):
            path = _scoped_file(source, raw)
            name = label + path.suffix
            shutil.copyfile(path, destination / name)
            return name

        reference = copy_proof(accepted['filename'], 'reference')
        measured['measured_reference'] = copy_proof(measured['measured_reference'], 'conditioning')
        measured['contact_sheet'] = copy_proof(measured['contact_sheet'], 'contact-sheet')
        measured['previews'] = [copy_proof(path, f'view-{index}') for index, path in enumerate(measured['previews'])]
        portable_report = destination / 'report.json'
        portable_report.write_text(json.dumps(measured, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        manifest = {
            'schema': 'jobia.3d-delivery-proof.v1',
            'status': 'completed',
            'accepted_reference': {
                'filename': reference, 'sha256': accepted['sha256'],
                'kind': accepted.get('kind', 'generated_reference'),
            },
            'delivered': {
                'sha256': delivered['sha256'], 'visual_contract': delivered['visual_contract'],
                'visual_report': portable_report.name, 'visual_report_sha256': _digest(portable_report),
                'source_report_sha256': delivered['visual_report_sha256'],
            },
        }
        (destination / 'job.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        verified = audit_delivery(asset, proof_directory=destination)
        if not verified['verified']:
            raise ValueError('Le dossier copié ne satisfait pas les contrôles de livraison')
        return verified
    except (OSError, ValueError, TypeError, KeyError, KeyboardInterrupt):
        shutil.rmtree(destination)
        raise
