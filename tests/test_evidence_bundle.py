from contextlib import nullcontext
import json

import pytest
from click.testing import CliRunner

from aurora_cli import cli
from aurora_cli.core import locations


@pytest.mark.parametrize('local', [False, True])
def test_portable_json_evidence_roundtrip(tmp_path, monkeypatch, local):
    mission_id = 'loc_' + 'a' * 32 if local else 'mis_example'
    receipt = {'id': 'ev_example', 'tool': 'read_file', 'ok': True, 'output': {'count': 4}}
    if local:
        checkpoint = locations.data_dir() / 'local-missions' / (mission_id + '.json')
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text(json.dumps({'id': mission_id, 'evidence': [receipt, {
            'id': 'ev_private', 'tool': 'read_file', 'ok': True, 'output': 'unrelated',
        }]}), encoding='utf-8')
    else:
        class Bridge:
            def mission_evidence(self, actual_mission, *, evidence_id):
                assert (actual_mission, evidence_id) == (mission_id, receipt['id'])
                return {'ok': True, 'mission_id': actual_mission, 'evidence_id': evidence_id, 'value': receipt}

        monkeypatch.setattr(cli, '_client', lambda: nullcontext(Bridge()))
    artifact = tmp_path / 'artifact.json'
    artifact.write_text('{"count":4}', encoding='utf-8')
    contract = tmp_path / 'contract.json'
    contract.write_text(json.dumps({'bindings': [{
        'path': '/count', 'source_pointer': '/output/count', 'evidence_id': receipt['id'],
    }], 'expressions': ['data["count"] > 0']}), encoding='utf-8')
    runner = CliRunner()
    export = runner.invoke(cli.main, ['missions', 'export-evidence', mission_id, str(artifact), str(contract)])
    assert export.exit_code == 0, export.output
    assert json.loads(export.output)['proof']['receipts'] == {receipt['id']: receipt}
    moved = tmp_path / 'moved'
    moved.mkdir()
    bundle = moved / 'bundle.json'
    bundle.write_text(export.output, encoding='utf-8')
    monkeypatch.setattr(cli, '_client', lambda: pytest.fail('offline verification opened a bridge'))
    verify_args = ['missions', 'verify-evidence', str(bundle), '--artifact', str(artifact)]
    verified = runner.invoke(cli.main, verify_args)
    assert verified.exit_code == 0, verified.output
    report = json.loads(verified.output)
    assert report['passed'] and report['external_artifact_checked']
    assert report['authenticity'] == 'not_authenticated'

    artifact.write_text('{"count":5}', encoding='utf-8')
    wrong_file = runner.invoke(cli.main, verify_args)
    assert wrong_file.exit_code == 1 and 'diffère' in wrong_file.output
    tampered = json.loads(export.output)
    tampered['proof']['receipts'][receipt['id']]['output']['count'] = 5
    bundle.write_text(json.dumps(tampered), encoding='utf-8')
    damaged = runner.invoke(cli.main, verify_args[:-2])
    assert damaged.exit_code == 1 and 'Empreinte' in damaged.output
