from contextlib import nullcontext
import json

import pytest
from click.testing import CliRunner

from aurora_cli import cli
from aurora_cli.core import locations
from aurora_cli.evidence_bundle import build_bundle, execution_record


@pytest.mark.parametrize('local', [False, True])
@pytest.mark.parametrize('with_execution', [False, True])
def test_portable_json_evidence_roundtrip(tmp_path, monkeypatch, local, with_execution):
    mission_id = 'loc_' + 'a' * 32 if local else 'mis_example'
    receipt = {'id': 'ev_example', 'tool': 'read_file', 'ok': True, 'output': {'count': 4}}
    state = {'id': mission_id, 'status': 'completed', 'request': 'fixture request', 'model': 'fixture:1',
             'context_tokens': 4096, 'attempt_elapsed_seconds' if local else 'elapsed_seconds': 2.5}
    if local:
        checkpoint = locations.data_dir() / 'local-missions' / (mission_id + '.json')
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text(json.dumps({**state, 'evidence': [receipt, {
            'id': 'ev_private', 'tool': 'read_file', 'ok': True, 'output': 'unrelated',
        }]}), encoding='utf-8')
    else:
        class Bridge:
            def mission_status(self, actual_mission):
                assert with_execution and actual_mission == mission_id
                return {'ok': True, **state}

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
    args = ['missions', 'export-evidence', mission_id, str(artifact), str(contract)]
    if with_execution:
        args.append('--with-execution')
    export = runner.invoke(cli.main, args)
    assert export.exit_code == 0, export.output
    proof = json.loads(export.output)['proof']
    assert proof['receipts'] == {receipt['id']: receipt}
    if with_execution:
        assert proof['execution']['duration_seconds'] == 2.5
        assert proof['execution']['duration_scope'] == ('local_attempt' if local else 'remote_admission_to_completion')
        assert 'fixture request' not in export.output
    else:
        assert 'execution' not in proof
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


@pytest.mark.parametrize(('remote_text', 'remote_path', 'remote_request', 'comparable', 'same', 'differences'), [
    ('{ "count": 4, "other": 4 }', '/count', 'paired request', True, True, []),
    ('{"count":5,"other":4}', '/count', 'paired request', True, False, ['/count']),
    ('{"count":4,"other":4}', '/other', 'paired request', False, True, []),
    ('{"count":4,"other":4}', '/count', 'different request', False, True, []),
    ('{"count":4,"other":4}', '/count', None, True, True, []),
])
def test_compare_evidence_checks_pair_and_reports_verified_paths(
        tmp_path, monkeypatch, remote_text, remote_path, remote_request, comparable, same, differences):
    def make(mission, artifact, path):
        evidence_id = 'ev_' + mission
        observed = json.loads(artifact)[path[1:]]
        local = mission.startswith('loc_')
        request = 'paired request' if local else remote_request
        record = execution_record({
            'status': 'completed', 'request': request,
            'attempt_elapsed_seconds' if local else 'elapsed_seconds': 1.0 if local else 2.0,
        }, local=local) if request is not None else None
        return build_bundle(mission, artifact, {'bindings': [{
            'path': path, 'evidence_id': evidence_id, 'source_pointer': '/output',
        }]}, lambda _: {'id': evidence_id, 'tool': 'read_file', 'ok': True, 'output': observed}, execution=record)

    left = tmp_path / 'local.json'
    right = tmp_path / 'remote.json'
    left.write_text(json.dumps(make('loc_' + 'a' * 32, '{"count":4,"other":4}', '/count')), encoding='utf-8')
    right.write_text(json.dumps(make('mis_' + 'b' * 16, remote_text, remote_path)), encoding='utf-8')
    monkeypatch.setattr(cli, '_client', lambda: pytest.fail('comparison opened a bridge'))
    result = CliRunner().invoke(cli.main, ['missions', 'compare-evidence', str(left), str(right)])
    assert result.exit_code == (0 if comparable and same else 1), result.output
    report = json.loads(result.output)
    assert report['same_json'] is same
    assert report['comparable'] is comparable
    assert report['same_bytes'] is (remote_text == '{"count":4,"other":4}')
    assert report['differing_verified_paths'] == differences
    assert report['execution_latency_measured'] is False
    expected_request = None if remote_request is None else remote_request == 'paired request'
    assert report['same_request'] is expected_request and report['durations_comparable'] is False
    assert report['same_contract'] is (remote_path == '/count')
    assert report['execution_records']['local']['duration_seconds'] == 1.0
    strict = CliRunner().invoke(cli.main, [
        'missions', 'compare-evidence', str(left), str(right), '--require-matching-request',
    ])
    assert strict.exit_code == (0 if comparable and same and expected_request else 1), strict.output
