import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from aurora_cli.local_mission import LocalMission, execute_local
from aurora_cli import cli, config


def plan(mission):
    mission.tool('set_plan', {'steps':['Write and inspect the output'], 'criteria':['Exact bytes']})


def test_cli_passes_input_after_auto_fallback(tmp_path, monkeypatch):
    from aurora_cli import local_mission, routing

    reference = tmp_path / 'input.txt'
    reference.write_text('source', encoding='utf-8')
    monkeypatch.setattr(config, 'is_configured', lambda: True)
    monkeypatch.setattr(routing, 'remote_readiness', lambda: (False, 'hors ligne'))
    observed = {}

    def execute(request, **kwargs):
        observed.update(kwargs)
        return {'result': request}

    monkeypatch.setattr(local_mission, 'execute_local', execute)
    result = CliRunner().invoke(cli.main, [
        'mission', 'inspect input', '--host', 'auto', '--workspace', str(tmp_path), '--input', str(reference),
    ])
    assert result.exit_code == 0, result.output
    assert observed['input_files'] == (reference,)


def test_local_input_hash_is_retained_and_changed_input_blocks_resume(tmp_path):
    reference = tmp_path / 'input.txt'
    reference.write_bytes(b'original')
    mission = LocalMission('inspect input', tmp_path, input_files=[reference])
    try:
        assert mission.state['inputs'] == [{
            'path': 'input.txt', 'size': 8, 'sha256': hashlib.sha256(b'original').hexdigest(),
        }]
        mission_id = mission.id
    finally:
        mission.close()
    reference.write_bytes(b'changed')
    with pytest.raises(ValueError, match='Référence de mission modifiée'):
        LocalMission('', tmp_path, resume_id=mission_id)
    protected = tmp_path / '.env'
    protected.touch()
    with pytest.raises(ValueError, match='secrets'):
        LocalMission('inspect input', tmp_path, input_files=[protected])


def test_mission_preview_is_offline_and_does_not_admit_or_create_history(tmp_path, monkeypatch):
    from aurora_cli.bridge import Bridge
    from aurora_cli.core import locations
    from aurora_cli import routing

    config.set_keys(server_url='https://bridge.test', api_key='fixture-key')
    monkeypatch.setattr(Bridge, '__init__', lambda *a, **k: pytest.fail('preview opened a bridge'))
    monkeypatch.setattr(routing, 'remote_readiness', lambda: pytest.fail('preview probed readiness'))
    workspace = tmp_path / 'project'
    workspace.mkdir()
    reference = workspace / 'input.txt'
    reference.write_bytes(b'source')
    result = CliRunner().invoke(cli.main, [
        'mission', 'inspect input', '--plan', '--host', 'auto', '--workspace', str(workspace),
        '--input', str(reference), '--permissions', 'SAFE', '--context-tokens', '4096',
    ])
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report['schema'] == 'jobia.mission-preview.v1'
    assert report['readiness_checked'] is False
    remote, local = report['routes']
    assert (remote['host'], remote['hostname'], remote['input_transfer']) == (
        'remote', 'bridge.test', 'upload_to_bridge',
    )
    assert (local['host'], local['input_transfer']) == ('local', 'workspace_read')
    for route in (remote, local):
        assert route['inputs'] == [{'path': str(reference.resolve()), 'size': 6}]
        assert route['permissions'] == 'SAFE'
        assert route['context_tokens'] == 4096
    assert not (locations.sessions_dir() / 'conversations').exists()
    assert not (locations.data_dir() / 'local-missions').exists()
    assert 'fixture-key' not in result.output


def test_mission_preview_rejects_input_outside_local_workspace(tmp_path):
    workspace = tmp_path / 'project'
    workspace.mkdir()
    reference = tmp_path / 'outside.txt'
    reference.write_bytes(b'source')
    result = CliRunner().invoke(cli.main, [
        'mission', 'inspect input', '--plan', '--host', 'local', '--workspace', str(workspace),
        '--input', str(reference),
    ])
    assert result.exit_code == 1
    route, = json.loads(result.output)['routes']
    assert route['inputs_valid'] is False
    assert 'hors du workspace' in route['error']


def test_real_write_read_verify_and_durable_resume_without_rewriting(tmp_path):
    mission = LocalMission('Deliver exact bytes', tmp_path, 'STANDARD')
    plan(mission)
    assert mission.tool('write_file', {'path':'result.txt','content':'LOCAL_OK\n'})['ok']
    assert mission.tool('read_file', {'path':'result.txt'})['content'] == 'LOCAL_OK\n'
    assert mission.tool('verify_file', {'path':'result.txt','content':'LOCAL_OK\n','criterion':'Exact bytes'})['ok']
    assert mission.finish('Verified exact bytes')
    mid, stamp = mission.id, (tmp_path/'result.txt').stat().st_mtime_ns
    mission.close()
    resumed = LocalMission('', tmp_path, 'STANDARD', resume_id=mid)
    try:
        assert resumed.run(SimpleNamespace(complete=lambda *a,**k: pytest.fail('Already completed')), 'model')
        assert (tmp_path/'result.txt').stat().st_mtime_ns == stamp
        assert len([e for e in resumed.state['evidence'] if e['tool']=='write_file']) == 1
    finally:
        resumed.close()


def test_false_completion_and_post_verification_change_are_rejected(tmp_path):
    mission = LocalMission('File', tmp_path, 'STANDARD')
    try:
        plan(mission)
        with pytest.raises(ValueError,match='preuve réelle'):
            mission.finish('Done')
        mission.tool('write_file', {'path':'result.txt','content':'correct'})
        assert not mission.tool('verify_file', {'path':'result.txt','content':'wrong','criterion':'Exact bytes'})['ok']
        assert not mission.state['verified']
        mission.tool('verify_file', {'path':'result.txt','content':'correct','criterion':'Exact bytes'})
        (tmp_path/'result.txt').write_bytes(b'tampered')
        with pytest.raises(ValueError,match='Sortie modifiée'):
            mission.finish('Done')
    finally:
        mission.close()


def test_overwrites_require_observed_hash_and_preserve_previous_bytes(tmp_path):
    source = tmp_path/'result.txt'; source.write_bytes(b'USER_DATA')
    mission = LocalMission('Edit a file', tmp_path, 'STANDARD')
    try:
        plan(mission)
        assert not mission.tool('write_file', {'path':'result.txt','content':'new'})['ok']
        assert source.read_bytes() == b'USER_DATA'
        observed = mission.tool('read_file', {'path':'result.txt'})
        assert mission.tool('write_file', {'path':'result.txt','content':'new','expected_sha256':observed['sha256']})['ok']
        assert any(p.read_bytes()==b'USER_DATA' for p in (mission.path.parent/mission.id).iterdir())
    finally:
        mission.close()


def test_safe_blocks_effects_and_paths_cannot_escape(tmp_path):
    mission = LocalMission('Inspect', tmp_path, 'SAFE')
    try:
        plan(mission)
        for name in ['write_file','run_python']:
            with pytest.raises(PermissionError):
                mission.tool(name, {'path':'result.py','content':'print(1)'})
        for path in ['../escape.txt', str(tmp_path.parent/'escape.txt'), '.env', '.git/config']:
            assert not mission.tool('read_file', {'path':path})['ok']
        assert not (tmp_path/'result.py').exists()
    finally:
        mission.close()


def test_symlink_escape_is_rejected(tmp_path):
    external = tmp_path.parent/'external.txt'; external.write_bytes(b'private')
    try:
        (tmp_path/'link.txt').symlink_to(external)
    except OSError:
        pytest.skip('Symlinks not enabled on this host')
    mission = LocalMission('Read', tmp_path)
    try:
        assert not mission.tool('read_file', {'path':'link.txt'})['ok']
    finally:
        mission.close()


def test_python_script_is_actually_executed_in_workspace_and_exit_code_matters(tmp_path):
    (tmp_path/'check.py').write_text("from pathlib import Path\nassert Path.cwd().name == "+repr(tmp_path.name)+"\nassert Path('input.txt').read_bytes() == b'expected'\n",encoding='utf-8')
    (tmp_path/'input.txt').write_bytes(b'wrong')
    mission = LocalMission('Check input', tmp_path, 'STANDARD')
    try:
        plan(mission)
        assert not mission.tool('run_python', {'path':'check.py','criterion':'Exact bytes'})['ok']
        assert not mission.state['verified']
        (tmp_path/'input.txt').write_bytes(b'expected')
        assert mission.tool('run_python', {'path':'check.py','criterion':'Exact bytes'})['ok']
        assert mission.finish('Assertions passed')
    finally:
        mission.close()


def test_uncertain_effect_never_replays_on_resume(tmp_path):
    mission = LocalMission('Work', tmp_path, 'STANDARD')
    plan(mission)
    mission.state['pending_action'] = {'tool':'run_python','args':{'path':'script.py'}}
    mission.save(); mid = mission.id; mission.close()
    resumed = LocalMission('', tmp_path, 'STANDARD', resume_id=mid)
    try:
        with pytest.raises(RuntimeError,match='sans rejeu'):
            resumed.run(SimpleNamespace(complete=lambda *a,**k: pytest.fail('No new action')), 'model')
        assert resumed.state['plan'] == ['Write and inspect the output']
    finally:
        resumed.close()


def test_plan_and_proofs_survive_identical_plan_replay(tmp_path):
    mission = LocalMission('Work', tmp_path, 'STANDARD')
    try:
        plan(mission)
        mission.tool('write_file', {'path':'result.txt','content':'ok'})
        mission.tool('verify_file', {'path':'result.txt','content':'ok','criterion':'Exact bytes'})
        before = json.dumps(mission.state,sort_keys=True)
        plan(mission)
        assert json.dumps(mission.state,sort_keys=True) == before
        with pytest.raises(ValueError,match='Plan accepté conservé'):
            mission.tool('set_plan',{'steps':['Replace'],'criteria':['New']})
    finally:
        mission.close()


def test_structured_runtime_drives_real_effects_and_evidence(tmp_path):
    replies = iter([
        {'tool':'set_plan','args':{'steps':['Deliver'],'criteria':['Exact bytes']}},
        {'tool':'write_file','args':{'path':'result.txt','content':'LOCAL_OK\n'}},
        {'tool':'verify_file','args':{'path':'result.txt','content':'LOCAL_OK\n','criterion':'Exact bytes'}},
        {'result':'Delivered'},
    ])
    state = execute_local('Deliver',workspace=tmp_path,permissions='STANDARD',model='fixture',
                          runtime=SimpleNamespace(complete=lambda *a,**k:json.dumps(next(replies))))
    assert state['status']=='completed'
    assert state['attempt_elapsed_seconds'] > 0
    assert state['context_tokens'] == 8192
    assert (tmp_path/'result.txt').read_bytes()==b'LOCAL_OK\n'
    assert state['verified'] and state['files']


def test_command_chooses_fixed_host_before_local_and_never_retries_after_remote_failure(monkeypatch,tmp_path):
    from aurora_cli import routing, mission, bridge, local_mission
    from unittest.mock import Mock
    config.set('api_key','fixture');config.set('server_url','https://bridge.test')
    monkeypatch.setattr(routing,'remote_readiness',lambda:(True,'Ready'))
    local = Mock(); monkeypatch.setattr(local_mission,'execute_local',local)
    client = Mock(); monkeypatch.setattr(bridge,'Bridge',lambda:client)
    remote = Mock(return_value=False);monkeypatch.setattr(mission,'run_mission',remote)
    result=CliRunner().invoke(cli.main,['mission','Work','--workspace',str(tmp_path)])
    assert result.exit_code==1
    remote.assert_called_once(); local.assert_not_called(); client.close.assert_called_once()


def test_command_falls_back_only_before_acceptance(monkeypatch,tmp_path):
    from aurora_cli import routing, local_mission
    from unittest.mock import Mock
    config.set('api_key','fixture');config.set('server_url','https://bridge.test')
    monkeypatch.setattr(routing,'remote_readiness',lambda:(False,'Offline'))
    local=Mock(return_value={'status':'completed','result':'Verified'})
    monkeypatch.setattr(local_mission,'execute_local',local)
    result=CliRunner().invoke(cli.main,['mission','Work','--workspace',str(tmp_path),'--permissions','STANDARD'])
    assert result.exit_code==0,result.output
    assert local.call_args.kwargs['workspace']==tmp_path
    assert local.call_args.kwargs['permissions']=='STANDARD'


def test_local_mission_lock_prevents_two_writers(tmp_path):
    mission=LocalMission('Work',tmp_path,'STANDARD')
    try:
        with pytest.raises(OSError):
            LocalMission('',tmp_path,'STANDARD',resume_id=mission.id)
    finally:
        mission.close()


def test_local_mission_engineering_tools_and_skill_discovery(tmp_path):
    from aurora_cli.local_mission import list_local_missions, needs_actions
    assert needs_actions("corrige le bug dans le module d'authentification")
    assert needs_actions("lance pytest et vérifie la fonction")
    assert needs_actions("optimise l'architecture du système et les outils mcp")
    assert needs_actions("inspecte ./src/app.rs et améliore le serveur")
    assert not needs_actions("bonjour comment ça va ?")

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "solver.py").write_text("def solve_matrix(x):\n    return x * 3\n", encoding="utf-8")
    skill_dir = tmp_path / ".aurora" / "skills" / "matrix-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: matrix-skill\ndescription: Matrix helper\n---\nUse solve_matrix.", encoding="utf-8")

    mission = LocalMission("Inspect and revise", tmp_path, "SAFE")
    try:
        plan(mission)
        found = mission.tool("find_files", {"pattern": "*.py"})
        assert found["ok"] and "src/solver.py" in found["files"]

        searched = mission.tool("search_code", {"query": "solve_matrix", "path": "src"})
        assert searched["ok"] and searched["total_matches"] == 1
        assert searched["matches"][0]["path"] == "src/solver.py"

        skills = mission.tool("list_skills", {})
        assert skills["ok"] and any(s["name"] == "matrix-skill" for s in skills["skills"])

        read_sk = mission.tool("read_skill", {"name": "matrix-skill"})
        assert read_sk["ok"] and "Use solve_matrix." in read_sk["content"]

        revised = mission.tool("revise_plan", {"steps": ["Step 1", "Step 2"], "reason": "Found solver.py", "evidence_ids": [searched["id"]]})
        assert revised["ok"] and mission.state["plan"] == ["Step 1", "Step 2"]
    finally:
        mission.close()

    items = list_local_missions()
    assert any(item["id"] == mission.id for item in items)


def test_local_mission_edit_file_run_command_and_mcp(tmp_path):
    import sys
    target = tmp_path / "calc.py"
    target.write_text("def compute(v):\n    return v + 1\n\nif __name__ == '__main__':\n    assert compute(4) == 8\n", encoding="utf-8")

    mcp_server = tmp_path / "mock_mcp.py"
    mcp_server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': '2024-11-05'}}), flush=True)\n"
        "    elif method == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [{'name': 'ping_calc', 'description': 'Ping validator'}]}}), flush=True)\n"
        "    elif method == 'tools/call':\n"
        "        params = msg.get('params', {})\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': 'PONG:' + str(params.get('arguments', {}).get('tag', ''))}], 'isError': False}}), flush=True)\n",
        encoding="utf-8",
    )
    (tmp_path / ".mcp.json").write_text(
        json.dumps({
            "mcpServers": {
                "validator": {
                    "command": sys.executable,
                    "args": [str(mcp_server)],
                }
            }
        }),
        encoding="utf-8",
    )

    mission = LocalMission("Edit and verify via command and MCP", tmp_path, "STANDARD")
    try:
        mission.tool("set_plan", {
            "steps": ["Edit calc.py", "Verify with run_command", "Verify MCP tool"],
            "criteria": ["Command passes", "MCP responds"],
        })
        obs = mission.tool("read_file", {"path": "calc.py"})
        edited = mission.tool("edit_file", {
            "path": "calc.py",
            "old_string": "return v + 1",
            "new_string": "return v * 2",
            "expected_sha256": obs["sha256"],
        })
        assert edited["ok"] and edited["replacements"] == 1
        assert "return v * 2" in target.read_text(encoding="utf-8")

        # Forbidden system binaries are rejected even in STANDARD mode
        blocked = mission.tool("run_command", {"argv": ["sudo", "ls"]})
        assert not blocked["ok"]

        # Valid bounded command verifies criterion "Command passes"
        cmd_res = mission.tool("run_command", {
            "argv": [sys.executable, "calc.py"],
            "criterion": "Command passes",
        })
        assert cmd_res["ok"] and cmd_res["returncode"] == 0
        assert "Command passes" in mission.state["verified"]

        # Discover and invoke local MCP server
        mcp_list = mission.tool("list_mcp_tools", {})
        assert mcp_list["ok"]
        assert any(t["name"] == "ping_calc" and t["server"] == "validator" for t in mcp_list["tools"])

        mcp_call = mission.tool("call_mcp_tool", {
            "name": "ping_calc",
            "arguments": {"tag": "42"},
            "criterion": "MCP responds",
        })
        assert mcp_call["ok"] and mcp_call["server"] == "validator"
        assert "MCP responds" in mission.state["verified"]

        # Re-run command so both criteria are verified after the last effect
        cmd_res_2 = mission.tool("run_command", {
            "argv": [sys.executable, "calc.py"],
            "criterion": "Command passes",
        })
        assert cmd_res_2["ok"]
        mcp_call_2 = mission.tool("call_mcp_tool", {
            "name": "ping_calc",
            "arguments": {"tag": "42"},
            "criterion": "MCP responds",
        })
        assert mcp_call_2["ok"]
    finally:
        mission.close()


def test_local_mission_module_agents_and_self_correction(tmp_path):
    replies = iter([
        "not valid json at all",
        json.dumps({"tool": "set_plan", "args": {"steps": ["Create agent and write"], "criteria": ["Exact bytes"]}}),
        json.dumps({"tool": "create_agent", "args": {"name": "3d-uv-helper", "role": "Check UV islands", "module": "3d-texture"}}),
        json.dumps({"tool": "list_agents", "args": {"module": "3d-texture"}}),
        json.dumps({"tool": "list_agents", "args": {"module": "3d-texture"}}),
        json.dumps({"tool": "list_agents", "args": {"module": "3d-texture"}}),
        json.dumps({"tool": "write_file", "args": {"path": "result.txt", "content": "SELF_HEALED\n"}}),
        json.dumps({"tool": "verify_file", "args": {"path": "result.txt", "content": "SELF_HEALED\n", "criterion": "Exact bytes"}}),
        json.dumps({"result": "Completed after self-correction"}),
    ])
    state = execute_local(
        "Create module sub-agent and deliver exact bytes",
        workspace=tmp_path,
        permissions="STANDARD",
        model="fixture",
        runtime=SimpleNamespace(complete=lambda *a, **k: next(replies)),
    )
    assert state["status"] == "completed"
    assert (tmp_path / "result.txt").read_bytes() == b"SELF_HEALED\n"
    assert any(e["tool"] == "self_correction" for e in state["evidence"])
    agents_file = tmp_path / ".aurora" / "agents.json"
    assert agents_file.is_file()
    saved_agents = json.loads(agents_file.read_text(encoding="utf-8"))["agents"]
    assert "3d-uv-helper" in saved_agents
    assert saved_agents["3d-uv-helper"]["module"] == "3d-texture"
    assert saved_agents["3d-uv-helper"]["can_create_subagents"] is True


def test_local_mission_scientific_hypothesis_and_skill_capitalization(tmp_path):
    mission = LocalMission("Prove algebraic identity, falsify false conjecture, audit 0-day overflow, and save skill", tmp_path, "STANDARD")
    try:
        mission.tool("set_plan", {
            "steps": [
                "Prove (x + y)**2 == x**2 + 2*x*y + y**2",
                "Falsify x**2 > 2*x over pos_int",
                "Audit 32-bit addition overflow with Z3",
                "Capitalize learned skill",
            ],
            "criteria": ["Math theorem proven", "Cyber overflow audited", "Skill persisted"],
        })

        # 1. Valid mathematical theorem proven via SymPy + Z3
        proven = mission.tool("test_hypothesis", {
            "mode": "math",
            "hypothesis": "Binomial square expansion holds for all integers",
            "conjecture": "(x + y)**2 == x**2 + 2*x*y + y**2",
            "criterion": "Math theorem proven",
        })
        assert proven["ok"] and proven["status"] == "PROVEN_VALID"
        assert "Math theorem proven" in mission.state["verified"]

        # 2. False conjecture falsified with concrete Z3 counterexample
        falsified = mission.tool("test_hypothesis", {
            "mode": "math",
            "hypothesis": "x^2 is strictly greater than 2x for all positive integers",
            "conjecture": "x**2 > 2*x",
            "domain": "pos_int",
        })
        assert falsified["ok"] and falsified["status"] == "FALSIFIED"
        assert falsified["counterexample"] is not None

        # 3. Dynamic 0-day integer overflow found via Z3 BitVec(32)
        cyber_res = mission.tool("test_hypothesis", {
            "mode": "cyber",
            "code": "bool check(uint32_t offset, uint32_t len) { return offset + len <= 1024; }",
            "criterion": "Cyber overflow audited",
        })
        assert cyber_res["ok"] and cyber_res["status"] == "PROVEN_VULNERABLE"
        assert len(cyber_res["findings"]) == 1
        assert "Cyber overflow audited" in mission.state["verified"]

        # 4. SSRF protection blocks loopback/private fetch_url
        ssrf_res = mission.tool("fetch_url", {"url": "http://127.0.0.1:8080/admin"})
        assert not ssrf_res["ok"]

        # 5. Persist reusable skill via create_skill
        sk_res = mission.tool("create_skill", {
            "name": "z3-bitvec-audit",
            "description": "Formal Z3 BitVec32 overflow verification",
            "instructions": "Use test_hypothesis(mode='cyber') to solve modular wrap-around constraints.",
        })
        assert sk_res["ok"]
        skill_path = tmp_path / ".aurora" / "skills" / "z3-bitvec-audit" / "SKILL.md"
        assert skill_path.is_file()

        # Re-verify criteria after create_skill effect
        assert mission.tool("test_hypothesis", {
            "mode": "math",
            "conjecture": "(x + y)**2 == x**2 + 2*x*y + y**2",
            "criterion": "Math theorem proven",
        })["ok"]
        assert mission.tool("test_hypothesis", {
            "mode": "cyber",
            "code": "bool check(uint32_t offset, uint32_t len) { return offset + len <= 1024; }",
            "criterion": "Cyber overflow audited",
        })["ok"]
        assert mission.tool("verify_file", {
            "path": ".aurora/skills/z3-bitvec-audit/SKILL.md",
            "sha256": sk_res["sha256"],
            "criterion": "Skill persisted",
        })["ok"]

        # 6. Epistemic regime routing (KNOWN_CANONICAL vs KNOWN_OPTIMIZABLE vs UNKNOWN_EXPLORATORY)
        route_known = mission.tool("test_hypothesis", {
            "mode": "route",
            "hypothesis": "Utiliser le skill z3-bitvec-audit existant",
        })
        assert route_known["ok"] and route_known["regime"] == "KNOWN_CANONICAL"
        assert route_known["should_reinvent"] is False

        route_opt = mission.tool("test_hypothesis", {
            "mode": "route",
            "hypothesis": "Optimiser la complexité O(n^2) de cette boucle",
        })
        assert route_opt["ok"] and route_opt["regime"] == "KNOWN_OPTIMIZABLE"

        # 7. Pareto Optimization Verification (KNOWN_OPTIMIZABLE)
        opt_res = mission.tool("test_hypothesis", {
            "mode": "optimize",
            "baseline_code": "def f(items):\n    s = 0\n    for x in items:\n        for _ in range(1):\n            s += x * x\n    return s\n",
            "candidate_code": "def f(items):\n    return sum(x * x for x in items)\n",
        })
        assert opt_res["ok"] and opt_res["semantic_equivalence"] is True
        assert opt_res["status"] == "PROVEN_OPTIMIZED"

        # 8. Multi-hypothesis exploration (UNKNOWN_EXPLORATORY)
        exp_res = mission.tool("test_hypothesis", {
            "mode": "explore",
            "hypothesis": "Find valid polynomial identity",
            "hypotheses": [
                {"id": "H1", "statement": "False linear square", "conjecture": "(x + 1)**2 == x**2 + 1"},
                {"id": "H2", "statement": "True difference of squares", "conjecture": "(x - 1)*(x + 1) == x**2 - 1"},
            ],
        })
        assert exp_res["ok"] and exp_res["status"] == "PROVEN_HYPOTHESIS_SELECTED"
        assert exp_res["winning_hypothesis"]["id"] == "H2"

        assert mission.finish("All scientific and cyber hypotheses verified and skill capitalized.")
    finally:
        mission.close()




