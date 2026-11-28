"""Command line entry point.

Two families of commands live side by side here. The local ones read and
write this machine only and work with no bridge configured; the remote ones
reuse :class:`aurora_cli.bridge.Bridge` and require a running bridge.

Global options are applied before the subcommand runs so that every command,
including ``--help``, sees the same theme and the same detected terminal
capabilities.
"""
from __future__ import annotations

import ipaddress
import json
import platform
import shutil
import socket
import sys
from pathlib import Path

import click


def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """Resolve ``*.trycloudflare.com`` through DNS-over-HTTPS.

    Short lived tunnel hostnames sometimes sit in a resolver cache that has
    not picked up the new record yet, which makes a freshly opened tunnel look
    like a dead server. Falling back to a public DoH resolver fixes that
    without touching the resolution of any other host.
    """
    try:
        return _ORIGINAL_GETADDRINFO(host, port, family, type, proto, flags)
    except socket.gaierror:
        if not host or "trycloudflare" not in host:
            raise
        import httpx

        for endpoint in (
            "https://1.1.1.1/dns-query",
            "https://dns.google/resolve",
        ):
            try:
                response = httpx.get(
                    endpoint,
                    params={"name": host, "type": "A"},
                    headers={"accept": "application/dns-json"},
                    timeout=5.0,
                    verify=True,
                )
                answers = [
                    item["data"]
                    for item in response.json().get("Answer", [])
                    if item.get("type") in (1, 5)
                ]
            except Exception:
                continue
            if answers:
                return _ORIGINAL_GETADDRINFO(answers[0], port, family, type, proto, flags)
        raise


_ORIGINAL_GETADDRINFO = socket.getaddrinfo
socket.getaddrinfo = _patched_getaddrinfo


import click  # noqa: E402,F811  (re-imported after the resolver shim on purpose)

from aurora_cli import __version__, brand, config, display, themes  # noqa: E402
from aurora_cli.core import capabilities, locations  # noqa: E402
from aurora_cli.core.providers import human_size  # noqa: E402
from aurora_cli.click_ui import AuroraGroup, ThemeGroup  # noqa: E402


def _excepthook(exc_type, exc, tb):
    """Pretty tracebacks, paid for only when something actually breaks.

    Installing rich.traceback eagerly cost ~17 ms of import time on every single
    command, including `--version`, for a feature that only runs on a crash.
    """
    try:
        from rich.traceback import install as install_rich_traceback

        install_rich_traceback(console=display.view.console, extra_lines=1)
    except Exception:
        return sys.__excepthook__(exc_type, exc, tb)
    return sys.__excepthook__(exc_type, exc, tb)


sys.excepthook = _excepthook


def _client(**kwargs):
    """The bridge client. Imported here because httpx is ~18 ms of import time
    that only the commands which actually talk to a bridge should pay for."""
    from aurora_cli.bridge import Bridge

    return Bridge(**kwargs)


def _apply_overrides(ctx) -> None:
    """Resolve the theme and capabilities once, before any subcommand runs."""
    parent = ctx.obj or {}
    caps = capabilities.detect()
    for key, value in (("color", parent.get("color")),
                       ("animation", parent.get("animation"))):
        if value:
            import os

            os.environ[brand.env(key)] = value
    caps = capabilities.detect()
    theme, source = themes.resolve(parent.get("theme", ""),
                                   caps, config.get("theme", ""))
    display.view = display.bind(theme=theme, caps=caps)
    ctx.obj = {
        "caps": caps,
        "theme": theme,
        "theme_source": source,
        "overrides": parent,
    }


def _normalize_tunnel_url(raw_url: str) -> str:
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        if url.startswith(("127.0.0.1", "localhost")):
            url = f"http://{url}"
        else:
            url = f"https://{url}"
    return url.rstrip("/")


def _probe_and_configure_tunnel(raw_url: str, *, check_only: bool = False) -> bool:
    """Configure and/or verify a tunnel or bridge URL (`jobia --config "<url>" [-check]`)."""
    import time as _time
    import httpx
    from aurora_cli.connect import _valid_url, discover_tunnel

    target_raw = (raw_url or "").strip()
    discovered_from_live = False
    if target_raw.lower() in ("auto", "discover", "live") or (not target_raw and check_only):
        if target_raw.lower() in ("auto", "discover", "live") or not config.resolve_server_url():
            try:
                target_raw = discover_tunnel()
                discovered_from_live = True
                display.info(f"Tunnel actif découvert sur aurora-live : {target_raw}")
            except Exception as exc:
                if not config.resolve_server_url():
                    display.error(f"Impossible de découvrir le tunnel depuis aurora-live : {exc}")
                    return False
                target_raw = config.resolve_server_url()
        else:
            target_raw = config.resolve_server_url()

    url = _normalize_tunnel_url(target_raw)
    try:
        _valid_url(url)
    except ValueError as exc:
        display.error(f"URL invalide ({url}) : {exc}")
        return False

    if not check_only:
        config.set_key("server_url", url)
        display.success(f"URL du pont enregistrée : {url}")
        display.hint(f"Fichier de configuration : {locations.config_file()}")

    # Probe /api/health and measure exact round-trip latency in ms
    t0 = _time.perf_counter()
    health_ok = False
    status_code = 0
    err_detail = ""
    try:
        resp = httpx.get(f"{url}/api/health", timeout=8.0, follow_redirects=True)
        latency_ms = (_time.perf_counter() - t0) * 1000.0
        status_code = resp.status_code
        payload = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        health_ok = (
            status_code == 200
            and isinstance(payload, dict)
            and (payload.get("ok") is True or payload.get("status") == "ok")
            and payload.get("service") == "aurora-bridge"
        )
        if not health_ok:
            err_detail = f"HTTP {status_code} (service={payload.get('service', 'inconnu')})"
    except Exception as exc:
        latency_ms = (_time.perf_counter() - t0) * 1000.0
        err_detail = f"{type(exc).__name__}: {exc}"

    if not health_ok and check_only and not discovered_from_live:
        display.error(f"Échec du test sur {url} ({latency_ms:.0f} ms) — {err_detail or 'pont injoignable'}")
        try:
            live_url = discover_tunnel()
            if live_url and live_url != url:
                display.hint(f"Astuce : le tunnel publié actuellement sur aurora-live est : {live_url}")
                display.hint(f'Lance : jobia --config "{live_url}" -check')
        except Exception:
            pass
        return False

    if not health_ok:
        display.warning(f"Attention : {url} a été enregistré mais ne répond pas actuellement ({err_detail}).")
        return False

    quality = (
        "EXCELLENTE" if latency_ms < 350
        else ("BONNE (Tunnel Cloudflare)" if latency_ms < 1000 else "LENTE / DÉGRADÉE")
    )
    if check_only:
        config.set_key("server_url", url)
    display.success(f"Connexion tunnel validée : {url} · HTTP 200 · {latency_ms:.0f} ms ({quality})")

    api_key = config.get("api_key", "")
    if api_key:
        try:
            with _client(server_url=url, api_key=api_key, timeout=10.0) as client:
                doc = client.doctor()
            if doc.get("ok") and doc.get("ready", True):
                hw = doc.get("hardware") or {}
                vram = hw.get("vram_total_gb", "?")
                ram = hw.get("ram_gb", "?")
                mod = doc.get("default_model") or "auto"
                display.success(f"Pont prêt pour les missions · GPU VRAM : {vram} Go · RAM : {ram} Go · Modèle : {mod}")
            elif doc.get("http_status") == 401:
                display.hint("Tunnel actif (authentification requise : lance `jobia connect` pour appairer cet appareil).")
            else:
                failed = [c.get("name", "?") for c in doc.get("checks", []) if c.get("ok") is False]
                if failed:
                    display.warning(f"Sous-systèmes signalés par doctor : {', '.join(failed)}")
        except Exception:
            pass
    return True


@click.group(cls=AuroraGroup, invoke_without_command=True, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--theme", "theme_opt", default="", help="Force a theme for this run only.")
@click.option(
    "--color",
    type=click.Choice(["auto", "always", "never"]),
    default="auto",
    help="Colour output policy.",
)
@click.option(
    "--animation",
    "anim_opt",
    type=click.Choice(["auto", "full", "reduced", "none"]),
    default="auto",
    help="Animation budget.",
)
@click.option(
    "--config",
    "config_url_opt",
    default="",
    help="Modifier l'URL du tunnel distant (ex: jobia --config \"https://...\" [-check] ou 'auto').",
)
@click.option(
    "--check",
    "check_tunnel_opt",
    is_flag=True,
    help="Tester la validité, la latence (ms) et l'état du tunnel (ex: jobia --config \"https://...\" -check).",
)
@click.version_option(__version__, prog_name=brand.APP_NAME.lower())
@click.pass_context
def main(ctx, theme_opt, color, anim_opt, config_url_opt, check_tunnel_opt):
    """Control a local model or a remote bridge from one terminal."""
    ctx.ensure_object(dict)
    overrides = {"theme": theme_opt}
    if color != "auto":
        overrides["color"] = color
    if anim_opt != "auto":
        overrides["animation"] = anim_opt
    ctx.obj.update(overrides)
    _apply_overrides(ctx)

    if config_url_opt or check_tunnel_opt:
        ok = _probe_and_configure_tunnel(config_url_opt, check_only=check_tunnel_opt)
        if not ok:
            raise click.exceptions.Exit(1)
        return

    if ctx.invoked_subcommand is None:
        import sys
        if sys.stdin.isatty() and sys.stdout.isatty():
            from aurora_cli.workspace import run_workspace
            run_workspace()
            return
        from aurora_cli.workspace import dashboard
        dashboard()
        display.hint(f"Commandes : {', '.join(sorted(main.commands))}")


@main.command()
@click.option("--server", default="", help="Bridge address; otherwise discover the tunnel.")
@click.option("--api-key", envvar=brand.env_legacy("api_key"), default="", help="Key already allowed by the bridge.")
@click.option("--interactive/--no-interactive", default=None, help="Open chat after pairing (default: interactive terminals only).")
def connect(server, api_key, interactive):
    """Pair this machine with a remote bridge."""
    from aurora_cli.connect import connect as do_connect

    if interactive is None:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if not do_connect(server=server, api_key=api_key, then_interactive=interactive):
        raise click.ClickException("La connexion au pont a échoué.")


@main.command()
def status():
    """Show the bridge status and the local model situation."""
    from aurora_cli.core.discovery import scan
    from aurora_cli.core.router import Router

    data = config.load()
    display.kv(brand.APP_NAME, data.get("server_url") or "(non configuré)")
    display.kv("Mode", data.get("mode", "auto"))
    display.kv("Pont", "configuré" if config.is_configured() else "non configuré")

    try:
        result = scan(deep=True)
    except Exception as error:  # a failing scan must not hide the bridge state
        display.warning(f"Scan local incomplet : {error}")
        return

    every = [m for p in result.providers for m in p.models] + result.loose_models
    if every:
        display.hint("")
        display.models_table(every)
    display.hint("")

    router = Router(mode=data.get("mode", "auto"), prefer=data.get("provider", ""),
                    result=result)
    router.note_remote(config.is_configured())
    route = router.route()
    if not route.ok:
        display.warning(
            "Aucun modèle joignable. Démarrez un runtime local ou configurez un pont distant."
        )
        display.hint(route.reason)
    elif route.kind == "local":
        display.success(f"Routage : local · {route.target} · {router.pick_model(route=route)}")
    else:
        display.success(f"Routage : distant · {route.target}")


@main.command()
@click.option("--remote", is_flag=True, help="Vérifier aussi la disponibilité réelle des missions du bridge.")
@click.option("--json", "as_json", is_flag=True, help="Émettre un diagnostic JSON exploitable.")
@click.option("--share", is_flag=True, help="Exporter un diagnostic expurgé, partageable et versionné.")
def doctor(remote, as_json, share):
    """Check the terminal, the configuration and the local runtimes."""
    from aurora_cli.core.discovery import scan
    from aurora_cli.renderer import native_binary

    ctx = click.get_current_context().find_root()
    caps = ctx.obj["caps"]
    path = locations.config_file()
    console = display.view.console

    checks = [
        {"name": "Système", "status": "ok", "detail": f"{caps.os_name} / python {platform.python_version()}"},
        {"name": "Terminal", "status": "ok" if caps.is_tty else "warn", "detail": f"tty={caps.is_tty} {caps.width}x{caps.height}"},
        {"name": "Couleur", "status": "ok", "detail": caps.color_depth},
        {"name": "Unicode", "status": "ok" if caps.unicode else "warn", "detail": str(caps.unicode)},
        {"name": "Animation", "status": "ok", "detail": caps.animation},
        {"name": "Thème", "status": "ok", "detail": f"{ctx.obj['theme'].id} ({ctx.obj['theme_source']})"},
        {"name": "Configuration", "status": "ok" if path.exists() else "warn", "detail": str(path)},
    ]
    native = native_binary()
    checks.append({"name":"Renderer", "status":"ok" if native else "warn",
                   "detail":"Natif disponible : "+native if native else
                   "Interface Python ; jobia renderer install installe le natif sans Cargo."})
    remote_data = None
    if remote:
        client = _client()
        try:
            remote_data = client.doctor()
        finally:
            client.close()
        checks.extend(remote_data.get("checks", []))
        if not remote_data.get("checks"):
            checks.append({"name": "Bridge", "status": "error", "ok": False,
                           "detail": remote_data.get("error", "Diagnostic distant incomplet")})
    ready = (bool(remote_data.get("ready", remote_data.get("ok", False)))
             if remote else True)
    if share:
        from aurora_cli import __version__

        click.echo(json.dumps({
            "schema": "jobia.diagnostic.v1",
            "version": __version__,
            "platform": platform.system(),
            "python": platform.python_version(),
            "terminal": {"interactive": caps.is_tty, "unicode": caps.unicode,
                         "columns": caps.width, "rows": caps.height},
            "renderer_available": bool(native),
            "configuration_present": path.exists(),
            "remote_checked": remote,
            "remote_ready": ready if remote else None,
        }, ensure_ascii=False))
    elif as_json:
        diagnostic = {"ok": ready, "scope": "remote" if remote else "local", "checks": checks}
        if remote_data is not None:
            diagnostic.update({key: remote_data[key] for key in (
                "gpu_ready", "hardware", "default_model", "models", "model_selection",
                "error", "error_kind", "error_type", "timeout_phase", "timeout_seconds",
            ) if key in remote_data})
        click.echo(json.dumps(diagnostic, ensure_ascii=False))
    else:
        display.doctor_results(checks)
        if not remote:
            display.hint("")
            result = scan()
            display.providers_table(result.providers)
    if not ready:
        raise click.exceptions.Exit(1)


@main.command()
@click.argument("level", required=False)
def permissions(level):
    """Show or set the bridge permission level."""
    if level:
        normalized = level.upper()
        if normalized not in config.PERMISSION_LEVELS:
            raise click.ClickException('Niveau inconnu. Valeurs : ' + ', '.join(config.PERMISSION_LEVELS))
        config.set("default_permissions", normalized)
        display.success(f"Niveau de permission : {normalized}")
        return
    display.kv("Niveau", config.get("default_permissions", "SAFE"))
    display.hint("Niveaux : " + ' | '.join(config.PERMISSION_LEVELS))


@main.command(name="mission")
@click.argument("request", required=False, default='')
@click.option("--model", default="", help="Server model to use.")
@click.option('--host', type=click.Choice(['auto', 'local', 'remote']), default=None,
              help='Exécution : PC fixe prêt en auto, sinon moteurs de cet ordinateur.')
@click.option('--workspace', type=click.Path(file_okay=False, path_type=Path), default=None,
              help='Dossier client : exécution locale ou réception des résultats distants.')
@click.option('--resume-local', default='', help='Reprendre la même mission locale depuis son checkpoint.')
@click.option('--input', 'input_files', type=click.Path(exists=True, dir_okay=False, path_type=Path), multiple=True,
              help='Joindre une référence (dans le workspace en local, transférée au bridge à distance).')
@click.option("--server-workspace", default=None, help="Working directory on the bridge host.")
@click.option("--permissions", type=click.Choice(config.PERMISSION_LEVELS, case_sensitive=False),
              default=None, help="Permissions for this mission; otherwise use the saved setting.")
@click.option("--context-tokens", type=click.IntRange(1024, 131072), default=None,
              help="Ollama context for this mission (more context needs more memory); otherwise use server defaults.")
@click.option('--plan', is_flag=True, help='Prévisualiser une nouvelle mission en JSON, hors ligne et sans admission.')
def mission(request, model, server_workspace, permissions, context_tokens, host, workspace, resume_local, input_files, plan):
    """Execute a mission on the selected host and retain real evidence."""
    from aurora_cli.core.conversation import Conversation
    if plan and resume_local:
        raise click.UsageError('--plan décrit une nouvelle mission ; --resume-local reprend un checkpoint existant.')
    project = workspace or Path.cwd()
    history = Conversation.open(project=project, create=False) if plan else Conversation.open(project=project)
    state = history.state if history is not None else {}
    retained = state.get('pending_request') or state.get('active_mission_id')
    mode = 'local' if resume_local else host or ('remote' if server_workspace is not None else config.get('mode','auto'))
    if retained and mode != 'remote' and not resume_local:
        raise click.ClickException('Mission distante déjà acceptée ou incertaine ; utilise /retry ou missions watch/resume. Aucun repli local.')
    if not request and not resume_local:
        raise click.UsageError('Une demande est requise pour une nouvelle mission.')
    if plan:
        if retained:
            raise click.ClickException('Mission distante déjà acceptée ou incertaine ; consulte son état avant une nouvelle demande.')
        report = _preview_mission(request, model, server_workspace, permissions, context_tokens,
                                  mode, project, input_files)
        click.echo(json.dumps(report, ensure_ascii=False))
        if not any(route['inputs_valid'] for route in report['routes']):
            raise click.exceptions.Exit(1)
        return
    remote = mode == 'remote'
    if mode == 'auto' and config.is_configured():
        from .routing import remote_readiness
        remote, reason = remote_readiness()
        if not remote:
            display.hint('PC fixe indisponible : '+reason+' · exécution locale avant acceptation.')
    if not remote:
        from .local_mission import execute_local
        try:
            references = {'input_files': tuple(path.resolve() for path in input_files)} if input_files else {}
            state = execute_local(request, workspace=workspace, model=model, **references,
                                  permissions=permissions or config.get('default_permissions','SAFE'),
                                  resume_id=resume_local, context_tokens=context_tokens or 8192)
            display.success(state['result'])
        except Exception as exc:
            raise click.ClickException(str(exc)) from exc
        return
    from aurora_cli.mission import run_mission
    from aurora_cli.bridge import Bridge
    client = Bridge()
    try:
        if not run_mission(client, request, workspace=str(workspace or Path.cwd()), model=model,
                           server_workspace=server_workspace,
                           context_tokens=context_tokens,
                           dispatch_state=history,
                           input_files=input_files,
                           permissions=permissions or config.get('default_permissions', 'AUTONOMOUS')):
            raise click.ClickException("La mission distante ne s'est pas terminée avec succès.")
    finally:
        client.close()


def _preview_mission(request, model, server_workspace, permissions, context_tokens, mode, workspace, input_files):
    from urllib.parse import urlsplit

    from .bridge import Bridge
    from .core.security import is_forbidden
    from .local_mission import workspace_target

    workspace = workspace.resolve()
    configured = config.is_configured()
    hosts = ('remote', 'local') if mode == 'auto' and configured else ('local',) if mode == 'auto' else (mode,)
    routes = []
    for candidate in hosts:
        remote = candidate == 'remote'
        route = {
            'host': candidate,
            'permissions': permissions or config.get('default_permissions', 'AUTONOMOUS' if remote else 'SAFE'),
            'context_tokens': context_tokens if remote else (context_tokens or 8192),
            'input_transfer': 'upload_to_bridge' if remote else 'workspace_read',
            'result_directory': str(workspace),
        }
        if remote:
            hostname = urlsplit(config.resolve_server_url()).hostname
            route['hostname'] = hostname
            route['server_workspace'] = (
                str(workspace) if server_workspace is None and hostname in ('localhost', '127.0.0.1', '::1')
                else server_workspace
            )
        try:
            if remote:
                paths = Bridge.reference_paths(request, input_files)
            else:
                if not workspace.is_dir() or is_forbidden(workspace):
                    raise ValueError('Workspace invalide ou système')
                paths = [workspace_target(workspace, str(path.resolve())) for path in input_files]
            route['inputs'] = [{'path': str(path), 'size': path.stat().st_size} for path in paths]
            route['inputs_valid'] = True
        except (OSError, ValueError) as exc:
            route.update(inputs=[], inputs_valid=False, error=str(exc))
        routes.append(route)
    return {
        'schema': 'jobia.mission-preview.v1',
        'mode': mode,
        'remote_configured': configured,
        'readiness_checked': False,
        'model_requested': model or None,
        'routes': routes,
    }


@main.command(name="clear")
@click.option('--all', 'all_projects', is_flag=True,
              help='Effacer les conversations locales de tous les dossiers.')
def clear_command(all_projects):
    """Effacer les conversations du dossier courant, avec sauvegarde locale."""
    from .core.conversation import clear_archives
    try:
        count, backup = clear_archives(all_projects=all_projects)
    except OSError as exc:
        raise click.ClickException(f'Nettoyage impossible : {exc}') from exc
    display.success(f'{count} conversation(s) locale(s) effacée(s).')
    if backup:
        display.kv('Sauvegarde', backup)
    display.hint('Les missions distantes et leurs fichiers sont conservés.')


@main.command(name="ui")
@click.option("--text", "text_mode", is_flag=True, help="Use the linear terminal interface.")
@click.option("--renderer", type=click.Choice(['auto','native','python']), default=None,
              help="Renderer plein écran. Auto utilise Rust si le binaire est installé.")
def ui_command(text_mode, renderer):
    """Open the full-screen workspace, or the linear interface with --text."""
    if text_mode:
        from .workspace import run_text_workspace
        if not sys.stdin.isatty():
            raise click.ClickException("Le mode texte nécessite une entrée interactive.")
        run_text_workspace()
    else:
        from .ui import run_ui
        run_ui(renderer=renderer)


@main.group(name="missions")
def missions_command():
    """List durable missions and resume retained execution state."""


@main.group(name="renderer")
def renderer_command():
    """Installer le renderer animé sans compilateur ni configuration distante."""


@renderer_command.command(name="install")
def renderer_install_command():
    """Télécharger et vérifier le binaire correspondant à cette version du CLI."""
    from .renderer_install import install_native
    try:
        path = install_native()
    except (OSError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    display.success('Renderer natif installé et vérifié.')
    display.kv('Binaire', str(path))
    display.hint('Lancez jobia ; aucun export JOBIA_NATIVE_BIN nécessaire.')


@missions_command.command(name="list")
@click.option("--json", "as_json", is_flag=True)
def missions_list_command(as_json):
    with _client() as client:
        result = _require_remote_ok(client.missions_list())
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False))
    else:
        if not result.get('missions'):
            display.hint('Aucune mission distante enregistrée.')
        for item in result.get('missions', []):
            display.kv(item['id'], item['status']+' · '+item['request'][:100])


@missions_command.command(name="evidence")
@click.argument("mission_id")
@click.option("--evidence-id", default="", help="Inspect one retained receipt by its actual ID.")
@click.option("--pointer", default="", help="RFC 6901 pointer within that complete receipt.")
@click.option("--tool", default="", help="Filter the retained receipt index by tool name.")
@click.option("--offset", type=click.IntRange(min=0), default=0)
@click.option("--limit", type=click.IntRange(1,64), default=16)
def missions_evidence_command(mission_id, evidence_id, pointer, tool, offset, limit):
    """Inspect retained observations and their actual JSON binding paths."""
    with _client() as client:
        result = _require_remote_ok(client.mission_evidence(mission_id,evidence_id=evidence_id,
            pointer=pointer,tool=tool,offset=offset,limit=limit))
    click.echo(json.dumps(result,ensure_ascii=False,indent=2))


@missions_command.command(name="export-evidence")
@click.argument("mission_id")
@click.argument("artifact", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("contract", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--with-execution", is_flag=True, help="Join recorded execution metadata for a completed mission.")
def missions_export_evidence(mission_id, artifact, contract, with_execution):
    """Export a JSON deliverable and selected tool receipts to stdout."""
    from contextlib import nullcontext
    import re

    from .evidence_bundle import MAX_BYTES, build_bundle, execution_record, read_text
    from .json_evidence import strict_json_text

    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', mission_id):
        raise click.BadParameter('Identifiant de mission invalide', param_hint='MISSION_ID')
    local = bool(re.fullmatch(r'loc_[0-9a-f]{32}', mission_id))
    try:
        artifact_text = read_text(artifact)
        spec = strict_json_text(read_text(contract))
        with nullcontext() if local else _client() as client:
            if local:
                checkpoint = locations.data_dir() / 'local-missions' / (mission_id + '.json')
                state = strict_json_text(read_text(checkpoint), max_chars=MAX_BYTES)
                if not isinstance(state, dict) or state.get('id') != mission_id:
                    raise ValueError('Checkpoint de mission incohérent')
                retained = {receipt['id']: receipt for receipt in state['evidence']}

            def load_receipt(receipt_id):
                if local:
                    if receipt_id not in retained:
                        raise ValueError('Reçu absent du checkpoint : ' + receipt_id)
                    return retained[receipt_id]
                result = _require_remote_ok(client.mission_evidence(mission_id, evidence_id=receipt_id))
                if result.get('mission_id') != mission_id or result.get('evidence_id') != receipt_id:
                    raise ValueError('Réponse du bridge liée à une autre preuve')
                if 'value' not in result or result.get('value_complete') is False:
                    raise ValueError('Le bridge ne fournit pas le reçu complet : ' + receipt_id)
                return result['value']

            execution = None
            if with_execution:
                if not local:
                    state = _require_remote_ok(client.mission_status(mission_id))
                    if state.get('id') != mission_id:
                        raise ValueError('État reçu pour une autre mission')
                execution = execution_record(state, local=local)
            bundle = build_bundle(mission_id, artifact_text, spec, load_receipt, execution=execution)
    except (KeyError, TypeError, OSError, ValueError, OverflowError, RecursionError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(bundle, ensure_ascii=False, separators=(',', ':')), nl=False)


@missions_command.command(name="verify-evidence")
@click.argument("bundle", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--artifact", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def missions_verify_evidence(bundle, artifact):
    """Recheck a portable proof and, optionally, the exact delivered file offline."""
    from .evidence_bundle import MAX_BYTES, read_text, verify_bundle
    from .json_evidence import strict_json_text

    try:
        report = verify_bundle(strict_json_text(read_text(bundle), max_chars=MAX_BYTES),
                               read_text(artifact) if artifact else None)
    except (KeyError, TypeError, OSError, ValueError, OverflowError, RecursionError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, ensure_ascii=False))


@missions_command.command(name="compare-evidence")
@click.argument("local", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.argument("remote", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--require-matching-request", is_flag=True, help="Require matching recorded request digests.")
def missions_compare_evidence(local, remote, require_matching_request):
    """Compare verified JSON results from an explicit local/remote pair offline."""
    from .evidence_bundle import MAX_BYTES, compare_bundles, read_text
    from .json_evidence import strict_json_text

    try:
        left, right = (strict_json_text(read_text(path), max_chars=MAX_BYTES) for path in (local, remote))
        report = compare_bundles(left, right)
    except (KeyError, TypeError, OSError, ValueError, OverflowError, RecursionError) as exc:
        raise click.ClickException(str(exc)) from exc
    request_confirmed = report['same_request'] is True
    if require_matching_request:
        report['matching_request_required'] = True
    click.echo(json.dumps(report, ensure_ascii=False))
    if not report['comparable'] or not report['same_json'] or (require_matching_request and not request_confirmed):
        raise click.exceptions.Exit(1)


@missions_command.command(name="resume")
@click.argument("mission_id")
@click.option("--model", default="", help="Continue the same objective using another available model.")
def missions_resume_command(mission_id, model):
    from .mission import run_mission
    with _client() as client:
        if not run_mission(client, "Reprise "+mission_id, workspace=str(Path.cwd()), resume_id=mission_id,model=model):
            raise click.ClickException("La reprise n’a pas confirmé le résultat demandé.")


@missions_command.command(name="watch")
@click.argument("mission_id")
def missions_watch_command(mission_id):
    """Reattach to a retained mission without executing it again."""
    from .mission import run_mission
    with _client() as client:
        if not run_mission(client,"Suivi "+mission_id,workspace=str(Path.cwd()),watch_id=mission_id):
            raise click.ClickException("La mission suivie n’a pas confirmé le résultat demandé.")


@missions_command.command(name="status")
@click.argument("mission_id")
@click.option("--json", "as_json", is_flag=True)
def missions_status_command(mission_id, as_json):
    """Inspect the live or retained status of a remote mission."""
    client = _client()
    try:
        result = _require_remote_ok(client.mission_status(mission_id))
    finally:
        client.close()
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    mission_data = result.get("mission") or result
    display.kv("ID", mission_data.get("id", mission_id))
    display.kv("Statut", mission_data.get("status", "inconnu"))
    if mission_data.get("request"):
        display.kv("Demande", str(mission_data.get("request"))[:160])
    if mission_data.get("model"):
        display.kv("Modèle", mission_data.get("model"))
    if mission_data.get("error"):
        display.warning(f"Erreur : {mission_data['error']}")
    elif mission_data.get("result"):
        display.print(str(mission_data["result"])[:500])
        if len(str(mission_data["result"])) > 500:
            display.hint("Aperçu limité à 500 caractères · --json conserve le résultat complet.")


@missions_command.command(name="stop")
@click.argument("mission_id")
def missions_stop_command(mission_id):
    """Request clean cancellation of a running remote mission."""
    client = _client()
    try:
        _require_remote_ok(client.mission_stop(mission_id))
        display.success(f"Arrêt demandé pour la mission : {mission_id}")
    finally:
        client.close()


@missions_command.command(name="local")
@click.option("--json", "as_json", is_flag=True)
def missions_local_command(as_json):
    """List local mission checkpoints stored on this machine."""
    from .local_mission import list_local_missions
    items = list_local_missions()
    if as_json:
        click.echo(json.dumps({"ok": True, "missions": items}, ensure_ascii=False, indent=2))
        return
    if not items:
        display.hint("Aucune mission locale enregistrée.")
        return
    for item in items:
        display.kv(item["id"], f"{item['status']} · {item['request'][:100]}")
        display.hint(f"  dossier : {item['workspace']} · reprendre : jobia mission --resume-local {item['id']}")


# --- Local commands -------------------------------------------------------

@main.group(name="theme", cls=ThemeGroup, invoke_without_command=True)
@click.pass_context
def theme_cmd(ctx):
    """Lister, prévisualiser et choisir une identité du terminal."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(theme_list)


@theme_cmd.command(name='list')
def theme_list():
    """Afficher les thèmes disponibles et le thème actif."""
    ctx = click.get_current_context().find_root()
    rows = [(candidate.id, candidate.label,
             candidate.description + (' (défaut)' if candidate.id == themes.DEFAULT_THEME_ID else ''))
            for candidate in themes.all_themes()]
    display.print(display.view.table('THÈMES', [('Nom', 'primary'), ('Identité', 'text'), ('Direction', 'muted')], rows))
    display.kv('Actuel', f"{ctx.obj['theme'].id} ({ctx.obj['theme_source']})")
    display.hint('theme preview NOM pour essayer · theme set NOM pour enregistrer')


def _known_theme(name):
    if not themes.is_known(name):
        raise click.BadParameter(f"Thème inconnu : {name}. Disponibles : {', '.join(themes.theme_ids())}")
    return themes.get(name)


@theme_cmd.command(name='set')
@click.argument('name')
def theme_set(name):
    """Enregistrer un thème pour les prochaines sessions."""
    chosen = _known_theme(name)
    config.set('theme', chosen.id)
    display.view.use_theme(chosen.id)
    display.banner(theme=chosen, animate=False)
    display.success(f'Thème enregistré : {chosen.id}')


@theme_cmd.command(name='preview')
@click.argument('name')
def theme_preview(name):
    """Prévisualiser un thème sans changer la configuration."""
    chosen = _known_theme(name)
    from . import graphics
    display.header(chosen.label, chosen.description)
    graphics.preview(display.view, chosen)
    display.hint('Aperçu uniquement · theme set '+chosen.id+' pour le conserver')


@main.command()
@click.option("--shallow", is_flag=True, help="Skip the filesystem walk (faster, misses on-disk models).")
@click.option("--provider", default="", help="Only report providers matching this name.")
def models(shallow, provider):
    """List every model found on this machine."""
    from aurora_cli.core.discovery import scan

    display.header("Modèles détectés")
    result = scan(deep=not shallow)
    everything = [m for p in result.providers for m in p.models] + result.loose_models
    selected = everything
    if provider:
        needle = provider.lower()
        selected = [m for m in selected if needle in m.name.lower() or needle in m.provider.lower()]
    if not selected:
        display.warning("Aucun modèle trouvé.")
        display.hint(
            "Essayez --deep, ou lancez un runtime (Ollama, LM Studio, llama.cpp) "
            "puis relancez jobia models."
        )
        return
    display.models_table(selected)
    total = sum(m.size_bytes for m in selected if m.size_bytes)
    if total:
        display.hint(f"Total : {human_size(total)}")


@main.command()
@click.argument("request", required=False)
@click.option("--tier", default=None, type=click.Choice(["light", "balanced", "max"]),
              help="Forcer un niveau de qualité au lieu du conseil automatique.")
@click.option("--json", "as_json", is_flag=True, help="Sort machine readable.")
@click.option("--verbose", is_flag=True, help="Show technical model references.")
def ask(request, tier, as_json, verbose):
    """Read a request and say what should be done about it.

    Matches the request against the agents, checks what this machine already
    has, and proposes a plan. Downloads nothing: acting on the plan is a
    separate, explicit step.
    """
    from aurora_cli.core.discovery import scan
    from aurora_cli.core.intent import recommend
    from aurora_cli.core.machine import profile

    if not request:
        display.hint("Décris ce que tu veux faire, par exemple :")
        display.hint('  jobia ask "génère une image de chaise en bois"')
        display.hint('  jobia ask "résume ce document puis fais un modèle 3D"')
        return

    prof = profile()
    result = scan(deep=True)
    found = [m for p in result.providers for m in p.models] + result.loose_models

    plan = recommend(request, prof, found)
    if as_json:
        # Roles by default, the same rule the human view follows, so the
        # machine-readable form cannot become a back door for the names the
        # user asked not to see.
        click.echo(json.dumps({
            "request": request,
            "headline": plan.headline(),
            "unknown": plan.unknown,
            "machine": prof.to_dict(),
            "steps": [{
                "agent": s.agent.id,
                "label": s.agent.label,
                "because": s.because,
                "satisfied": s.satisfied,
                "local_possible": s.local_possible,
                "tier": s.tier,
                "already": [m.name if verbose else "installé" for m in s.satisfied_by],
                "would_download": (s.artifact.ref if verbose else
                                   (s.artifact.label if s.artifact else "")),
                "extra": list(s.extra_refs) if verbose else
                        [f"{len(s.extra_refs)} dépendance(s)" for _ in s.extra_refs],
                "blocked": s.blocked_reason,
            } for s in plan.steps],
            "downloads": ([a.ref for a in plan.planned_downloads()] if verbose else
                          [a.label for a in plan.planned_downloads()]),
        }, ensure_ascii=False, indent=2))
        return

    display.header(f"Demande : {request}")
    display.hint(plan.headline())
    if plan.unknown:
        display.warning(plan.note)
        return

    for step in plan.steps:
        tag = "PRÊT" if step.satisfied else ("LOCAL" if step.local_possible else "DISTANT")
        display.print(f"  [{tag}] {step.agent.label} — {step.because}")
        if step.satisfied:
            for model in step.satisfied_by:
                size = f" ({human_size(model.size_bytes)})" if model.size_bytes else ""
                name = model.name if verbose else "déjà installé"
                display.print(f"      déjà là : {name}{size}")
        elif step.local_possible and step.artifact:
            display.print(f"      à installer : {step.artifact.label} "
                          f"[{step.tier}] ~{human_size(step.artifact.bytes or 0)}, "
                          f"~{step.artifact.ram_gb:.0f} Go RAM")
            if step.tier_reason:
                display.hint(f"      {step.tier_reason}")
            if step.extra_refs:
                shown = (", ".join(step.extra_refs) if verbose
                         else f"{len(step.extra_refs)} dépendance(s)")
                display.print(f"      + {shown}")
        elif not step.local_possible:
            display.hint(f"      {step.blocked_reason}")

    downloads = plan.planned_downloads()
    if downloads:
        total = sum(a.bytes or 0 for a in downloads)
        display.hint(f"Total à télécharger : {human_size(total)} "
                     f"({len(downloads)} modèle(s), sans doublon).")
        first = downloads[0]
        forced = f" --tier {tier}" if tier else ""
        display.hint(f"Pour commencer : jobia provision-install {first.agent_id}{forced}")
    else:
        display.success("Rien à télécharger pour cette demande.")

    # If a 3D engine is available locally, offer to run it.
    from aurora_cli.core.engine3d import find_hunyuan3d
    engine = find_hunyuan3d()
    if engine and engine.available:
        display.hint(f"Moteur 3D local détecté : {engine.name} — "
                     f"jobia generate-3d --image <fichier> --output <fichier.glb>")


@main.command(name="verify-3d")
@click.argument("asset", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--proof", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--export-proof", type=click.Path(file_okay=False, path_type=Path))
def verify_3d(asset, proof, export_proof):
    """Verify a GLB against retained or portable delivery evidence."""
    from .core.delivery_audit import audit_delivery, export_delivery_proof

    if proof is not None and export_proof is not None:
        raise click.UsageError('--proof et --export-proof sont incompatibles')
    try:
        report = (export_delivery_proof(asset, export_proof) if export_proof is not None
                  else audit_delivery(asset, proof_directory=proof))
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(report, ensure_ascii=False))
    if not report['verified']:
        raise click.exceptions.Exit(1)


@main.command(name="create-3d")
@click.argument("prompt")
@click.option("--output", default=None, help="Delivery directory (otherwise inferred from the request)")
@click.option("--safe-mode", is_flag=True, help="Force CPU mode (slower)")
@click.option("--max-retries", default=2, help="Max retries for VLM rejection")
@click.option("--no-texture", is_flag=True, help="Skip PBR texturing (faster)")
def create_3d(prompt, output, safe_mode, max_retries, no_texture):
    """Run or resume the same checked 3D pipeline as the JOBIA workspace."""
    import os
    from .core.pipeline import run_pipeline
    from .core.request_spec import parse_creation_request
    from .workspace import show_pipeline_stage
    spec = parse_creation_request(prompt, Path(output) if output else None)

    display.header(f"Pipeline 3D autonome : {prompt}")
    if safe_mode:
        display.hint("Mode sûr activé (CPU only, sans GPU)")
    display.hint(f"Destination : {spec.output_dir}")
    previous_device = os.environ.get("JOBIA_DEVICE")
    try:
        if safe_mode:
            os.environ["JOBIA_DEVICE"] = "cpu"
        result = run_pipeline(prompt, spec.output_dir, max_retries=max_retries,
                              texture=not no_texture, progress=show_pipeline_stage)
    finally:
        if previous_device is None:
            os.environ.pop("JOBIA_DEVICE", None)
        else:
            os.environ["JOBIA_DEVICE"] = previous_device

    if result.success:
        display.success(f"Mesh 3D généré : {result.final_output}")
        display.hint(f"Dossier : {result.final_output.parent}")
        display.hint(f"Temps total : {sum(s.duration_s for s in result.stages):.1f}s")
    else:
        display.warning(f"Travail conservé, sans livraison validée. Diagnostic : {result.checkpoint}")
        raise SystemExit(1)


@main.command(name="generate-3d")
@click.option("--image", required=True, help="Source image (PNG/JPG)")
@click.option("--output", required=True, help="Output .glb path")
@click.option("--no-texture", is_flag=True, help="Skip PBR texturing (geometry only)")
def generate_3d(image, output, no_texture):
    """Generate a 3D mesh from an image using the local Hunyuan3D pipeline."""
    from aurora_cli.core.engine3d import find_hunyuan3d, generate_mesh

    engine = find_hunyuan3d()
    if not engine or not engine.available:
        display.error("Hunyuan3D non trouvé localement.")
        display.hint("JOBIA ne trouve pas encore le moteur 3D adapté ; utilise create-3d pour le préparer automatiquement.")
        raise click.exceptions.Exit(1)

    image_path = Path(image).expanduser().resolve()
    output_path = Path(output).expanduser().resolve()

    if not image_path.exists():
        display.error(f"Image introuvable : {image_path}")
        raise click.exceptions.Exit(1)

    display.header(f"Génération 3D : {image_path.name}")
    display.hint(f"Moteur : {engine.name}")
    display.hint(f"Texture PBR : {'oui' if not no_texture else 'non'}")
    display.hint(f"Sortie : {output_path}")
    display.hint("Génération en cours... (peut prendre plusieurs minutes)")

    success, log = generate_mesh(engine, image_path, output_path, paint=not no_texture)

    if success:
        display.success(f"Mesh généré : {output_path}")
    else:
        display.error("La génération a échoué.")
        display.hint(log[-500:])
        raise click.exceptions.Exit(1)


@main.command()
def machine():
    """Measure what this machine can run, right now.

    Read live, never cached: the verdict changes when you close a browser, and
    provisioning against a stale reading is how a machine gets OOM-killed
    mid-download.
    """
    from aurora_cli.core.machine import profile

    prof = profile()
    display.machine_table(prof)
    display.hint(prof.reason())


@main.command(name="agents-capabilities")
def agents_capabilities_cmd():
    """List the agents JOBIA can delegate, and whether this machine can host them.

    Roles, not model names: which model satisfies a job is decided later, from
    what the scan found and what this machine can actually run.
    """
    from aurora_cli.core.agents import AGENTS
    from aurora_cli.core.machine import profile

    prof = profile()
    display.agents_capability_table(AGENTS, prof)
    display.hint(prof.reason())


@main.command()
@click.argument("agent_id", required=False)
def provision(agent_id):
    """Show what an agent needs, what is already here, and what is missing.

    Never downloads anything on its own. Read-only by design: installing is a
    separate, explicit step so a status check can never cost gigabytes.
    """
    from aurora_cli.core import agents as agents_mod
    from aurora_cli.core.discovery import scan
    from aurora_cli.core.machine import profile
    from aurora_cli.core.planner import missing_for
    from aurora_cli.core import catalog
    from aurora_cli.core import provision as prov

    prof = profile()
    result = scan(deep=True)
    found = [m for p in result.providers for m in p.models] + result.loose_models

    if agent_id:
        agent = agents_mod.get(agent_id)
        if agent is None:
            display.error(f"Agent inconnu : {agent_id}")
            display.hint("Jobia agents-capabilities pour la liste.")
            raise SystemExit(2)
        selected = [agent]
    else:
        selected = list(agents_mod.AGENTS)

    for agent in selected:
        display.header(agent.label)
        display.print(f"  {agent.note}")
        already = missing_for(agent, found)
        if already:
            display.success(f"Déjà disponible sur cette machine :")
            for model in already:
                size = f" — {human_size(model.size_bytes)}" if model.size_bytes else ""
                display.print(f"    • {model.name} ({model.capability}){size}")
            prov.record_existing([m.path for m in already if m.path], agent=agent.id)
            display.hint("Aucun téléchargement nécessaire pour cet agent.")
            continue
        display.warning("Aucun modèle pour cet agent sur cette machine.")
        if not agent.can_run_here(prof):
            display.hint(
                f"Cette machine a {prof.total_ram_gb:.0f} Go de RAM : "
                f"l'agent {_agent_label(agent)} ne pourra pas tourner en local."
            )
            continue
        tiers = catalog.available_tiers(agent, prof)
        if not tiers:
            display.hint("Cette machine ne peut pas l'exécuter en local : "
                         "l'agent passera par le service distant.")
            continue
        display.print("  Choix possibles, adaptés à cette machine :")
        for tier_name in tiers:
            artifact = catalog.resolve(agent, prof, tier_name)
            if artifact is None:
                continue
            size = f"~{human_size(artifact.bytes or 0)}" if artifact.bytes else "distant"
            display.print(f"    • {artifact.label} — {size}, "
                          f"~{artifact.ram_gb:.0f} Go de RAM [{tier_name}]")
        display.hint(
            f"Aucun téléchargement lancé. Pour installer : "
            f"jobia provision-install {agent.id} --tier {catalog.recommended_tier(agent, prof)}"
        )


def _agent_label(agent) -> str:
    return agent.label


@main.command(name="provision-install")
@click.argument("agent_id")
@click.option("--tier", default=None, type=click.Choice(["light", "balanced", "max"]),
              help="Qualité voulue. Par défaut, la meilleure que la machine tienne.")
@click.option("--agent-job", default="", help="Intitulé de la tâche, pour le registre.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--dry-run", is_flag=True, help="Show what would be done, fetch nothing.")
@click.option("--verbose", is_flag=True, help="Show technical model references.")
@click.option("--strategy", default="auto",
              type=click.Choice(["auto", "now", "wait", "report"]),
              help="now: un modèle plus petit tout de suite. wait: tenir "
                   "jusqu'à ce que la mémoire suffise. report: rien changer, "
                   "expliquer ce qui occupe la mémoire.")
@click.option("--wait", "wait", default=0, type=int, metavar="SECONDES",
              help="With --strategy wait, how long to hold the request.")
def provision_install(agent_id, tier, agent_job, yes, dry_run, verbose, strategy, wait):
    """Install what an agent needs, after asking, and record its provenance.

    Never touches a model that was already on the machine: the scan decides
    first, and the ledger records only what this command fetched.
    """
    from aurora_cli.core import agents as agents_mod
    from aurora_cli.core import catalog, fetcher, governor
    from aurora_cli.core.discovery import scan
    from aurora_cli.core.machine import profile
    from aurora_cli.core.planner import missing_for

    agent = agents_mod.get(agent_id)
    if agent is None:
        display.error(f"Agent inconnu : {agent_id}")
        display.hint("Jobia agents-capabilities pour la liste.")
        raise SystemExit(2)

    prof = profile()
    result = scan(deep=True)
    found = [m for p in result.providers for m in p.models] + result.loose_models

    already = missing_for(agent, found)
    if already:
        display.header(agent.label)
        display.success("Un modèle est déjà présent, rien à installer :")
        for model in already:
            size = f" — {human_size(model.size_bytes)}" if model.size_bytes else ""
            display.print(f"  • {model.name} ({model.capability}){size}")
        return

    tiers = catalog.available_tiers(agent, prof)
    if not tiers:
        display.header(agent.label)
        display.warning("Cette machine ne peut pas exécuter cet agent en local.")
        display.hint(f"RAM : {prof.total_ram_gb:.0f} Go au total, "
                     f"{prof.free_ram_gb:.0f} Go libres. Utilise le service distant.")
        return

    # The governor turns the measurement into a decision. With a tier asked for
    # explicitly it will wait rather than quietly hand over a smaller model,
    # because "the most powerful one" and "whatever fits right now" are
    # different requests and only the second one is served by stepping down.
    decision = governor.decide(agent, prof, want=tier or "",
                               strategy=strategy)

    if decision.strategy == "report":
        # Asked to change nothing: explain and stop. Continuing here would
        # have started a download the user explicitly said not to start.
        display.header(f"{agent.label} — état de la mémoire")
        for reason in decision.reasons:
            display.hint(reason)
        if decision.held_by:
            display.print("  Ce qui occupe la mémoire :")
            for name, gb in decision.held_by:
                display.print(f"    {name} : {gb:.1f} Go")
            display.hint("Fermer une de ces applications libère la mémoire ; "
                         "JOBIA ne ferme rien à ta place.")
        if tiers:
            display.hint(f"Niveaux possibles ici : {', '.join(tiers)}.")
        return

    if decision.strategy == "wait":
        display.header(f"{agent.label} — en attente de mémoire")
        for reason in decision.reasons:
            display.hint(reason)
        for name, gb in decision.held_by:
            display.print(f"    {name} occupe {gb:.1f} Go")
        if decision.fallback_tier:
            display.hint(f"Ou alors : --strategy now installe le niveau "
                         f"« {decision.fallback_tier} » tout de suite.")
        if not wait or dry_run:
            display.hint("Relance avec --wait pour tenir jusqu'à ce que la "
                         "mémoire se libère.")
            return

        display.hint(f"Attente {max(0, wait)} s… (Ctrl-C pour arrêter)")

        def _update(free_gb, remaining):
            display.hint(f"{free_gb:.1f} Go libres, encore {int(remaining)}s")

        if not governor.wait_until(agent, decision.tier, machine=prof,
                                   seconds=wait, on_update=_update):
            display.warning(f"Pas assez de mémoire après {wait}s.")
            for name, gb in decision.held_by:
                display.print(f"    {name} occupe {gb:.1f} Go")
            display.hint("Ferme une application, ou accepte un modèle plus "
                         "léger avec --strategy now.")
            return
        display.success("Mémoire libérée, le niveau demandé est possible.")
        prof = profile()

    chosen = decision.tier or decision.fallback_tier or catalog.recommended_tier(agent, prof)
    artifact = decision.artifact or catalog.resolve(agent, prof, chosen)
    if artifact is None:
        display.error(f"Aucun artefact pour le niveau {chosen} sur cette machine.")
        raise SystemExit(2)
    for reason in decision.reasons:
        display.hint(reason)

    ok, detail = fetcher.check_runtime(artifact)
    display.header(f"{agent.label} — {artifact.label}")
    # The technical ref is deliberately withheld. The user asked to be told
    # which role is being prepared, not which weights are being written, and a
    # ref in the confirmation prompt is also a ref in the scrollback, the
    # screenshot and the shell history.
    if verbose:
        display.print(f"  Modèle     : {artifact.ref}")
    else:
        display.hint("  (le détail technique est disponible avec --verbose)")
    display.print(f"  Runtime    : {artifact.runtime}")
    display.print(f"  Mémoire    : ~{artifact.ram_gb:.0f} Go")
    display.print(f"  Télécharg. : ~{human_size(artifact.bytes or 0)}")
    if artifact.note:
        display.print(f"  {artifact.note}")
    if artifact.required_with:
        display.hint(f"Dépend aussi d'un conditionneur ; --verbose pour le détail.")
    if not ok:
        display.warning(detail)
        if not dry_run:
            raise SystemExit(3)

    if not tiers or chosen != tiers[-1]:
        display.hint(f"Niveaux possibles ici : {', '.join(tiers)}.")

    if dry_run:
        try:
            plan = fetcher.preflight(artifact, prof)
        except fetcher.ProvisionError as exc:
            display.error(str(exc))
            raise SystemExit(3)
        display.hint(f"Destination : {plan.target}")
        for command in plan.commands:
            display.print(f"  $ {command[0]} …" if not verbose else f"  $ {' '.join(command)}")
        display.success("Simulation terminée, rien n'a été téléchargé.")
        return

    if prof.under_pressure:
        display.warning(
            f"{prof.free_ram_gb:.0f} Go de RAM libres. Télécharger maintenant "
            f"risque l'OOM pendant l'exécution.")

    if not yes and not display.confirm(
            f"Installer {agent.label} — {artifact.label} "
            f"(~{human_size(artifact.bytes or 0)}) ?",
            default=False):
        display.hint("Annulé. Aucun téléchargement.")
        return

    try:
        plan, size = fetcher.install(
            artifact, prof, agent=agent.id, job=agent_job,
            progress=lambda msg: display.hint(msg))
    except fetcher.ProvisionError as exc:
        display.error(str(exc))
        raise SystemExit(3)
    except KeyboardInterrupt:
        display.warning("Téléchargement interrompu.")
        display.hint("Relance la même commande : les fichiers déjà téléchargés "
                     "seront conservés.")
        raise SystemExit(130)

    display.success(f"{artifact.label} installé ({human_size(size)}).")
    display.hint("Enregistré au registre : jobia provision-clean pourra le "
                 "supprimer, et lui seul.")


@main.command(name="provision-clean")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def provision_clean(yes):
    """Remove what JOBIA installed. Never touches a model you already had.

    Only paths recorded in the ledger with owned=True are candidates, so a
    pre-existing model (a TRELLIS, a Hunyuan) is structurally unreachable from
    this command.
    """
    from aurora_cli.core import provision as prov

    records = prov.removable()
    if not records:
        display.success("Rien à supprimer : JOBIA n'a installé aucun modèle ici.")
        return

    display.header("Installé par JOBIA, suppression possible")
    total = 0
    for record in records:
        size = prov.record_size(record)
        total += size
        when = record.installed_at_label or "date inconnue"
        label = (record.path if record.kind == "ollama-model"
                 else Path(record.path).name)
        display.print(f"  • {label} — {prov.human(size)} ({when})")
    display.hint(f"Espace récupérable : {prov.human(total)}")

    if not yes and not display.confirm("Supprimer ces modèles ?", default=False):
        display.hint("Annulé. Rien n'a été supprimé.")
        return

    removed: list[str] = []
    for record in records:
        if record.kind == "ollama-model":
            tag = record.path.split(":", 1)[1] if ":" in record.path else record.path
            ok, detail = _ollama_remove(tag)
            if ok:
                removed.append(record.path)
                display.success(f"Désinstallé (Ollama) : {tag}")
            else:
                display.error(f"Impossible de désinstaller {tag} : {detail}")
            continue
        if not _safe_to_remove(record):
            display.warning(
                f"Refusé : {record.path} n'est pas un emplacement de modèle "
                f"reconnu. Rien n'a été touché.")
            continue
        try:
            path = Path(record.path)
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
            removed.append(record.path)
            display.success(f"Supprimé : {record.path}")
        except OSError as exc:
            display.error(f"Impossible de supprimer {record.path} : {exc}")

    if removed:
        prov.save_ledger([r for r in prov.load_ledger()
                          if r.path not in set(removed)])
    if not removed:
        display.warning("Rien n'a été supprimé.")


def _ollama_remove(tag: str) -> tuple[bool, str]:
    """Uninstall one Ollama tag, without touching the rest of the store.

    ``ollama rm <tag>`` removes exactly that model. Never a directory: the
    store is shared, and deleting it would take every model the user has.
    """
    if not shutil.which("ollama"):
        return False, "Ollama absent."
    try:
        import subprocess
        result = subprocess.run(["ollama", "rm", tag], capture_output=True,
                                text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "").strip()[:200]
    return True, ""


def _safe_to_remove(record) -> bool:
    """Final guard before a delete: refuse anything outside a model location.

    The ledger is the primary guard; this is the backstop for a hand-edited
    or corrupted ledger. Refusing a path that is not under a model root means
    a bad record costs a warning, not a filesystem.
    """
    path = Path(record.path).expanduser()
    if not path.exists():
        return False
    root = (locations.data_dir() / "models").resolve()
    return not path.is_symlink() and path.resolve() != root and path.resolve().is_relative_to(root)


# --- Engine Lifecycle Commands ---


@main.command(name="adapters")
@click.option("--capability", default=None, help="Only report this capability")
@click.option("--check-spec", multiple=True,
              help="Report whether a model spec has a runner; repeatable")
def adapters(capability, check_spec):
    """Show the declared runners, and which model specs have none.

    Read-only. This is the honest picture of what this machine can actually
    execute: a spec with no runner is a capability that does not work here, and
    the command says so by name instead of leaving it to be discovered.
    """
    from aurora_cli.adapters import AdapterRegistry

    registry = AdapterRegistry()
    display.header("Runners déclarés")
    for entry in registry.describe():
        scope = ", ".join(entry["specs"]) or "n'importe quel spec"
        display.print(f"  {entry['id']} [{entry['capability']}] {'texture ' if entry['texturing'] else ''}")
        display.hint(f"    specs : {scope}")
        display.hint(f"    fournit : {', '.join(entry['provides'])}")
    if check_spec:
        display.header("Specs sans runner")
        for spec in check_spec:
            cap = capability or "3d"
            runner, reason = registry.resolve(cap, spec)
            if runner:
                display.success(f"{spec} -> {runner.id}")
            else:
                display.hint(f"{spec} : {reason}")
    return


@main.command(name="run")
@click.option("--capability", "caps", multiple=True,
              help="Capability to improve; repeatable. Defaults to 3d.")
@click.option("--fixture", type=click.Path(exists=True, dir_okay=False),
              help="Image used as the 3D probe fixture")
@click.option("--no-research", is_flag=True, help="Only consider installed engines")
@click.option("--goal", default="", help="Task prompt used to compare candidates")
@click.option("--receipt", type=click.Path(dir_okay=False),
              default=None, help="Where to write the JSON run report")
def run(caps, fixture, no_research, goal, receipt):
    """Drive bounded, evidence-based improvement, unattended.

    Never asks a question and never waits. Each pass re-probes every capability
    using what the previous pass learned, and the run stops when a full pass
    promotes nothing within the available candidate set. Bounds come from
    policies/quality.toml so the loop cannot spin forever.
    """
    from aurora_cli.autonomous import run_autonomous

    capabilities = list(caps) or ["3d"]
    researcher = None
    if not no_research:
        try:
            from aurora_cli.research import HuggingFaceResearcher

            researcher = HuggingFaceResearcher()
        except Exception as exc:
            display.hint(f"Recherche indisponible ({exc}) : moteurs locaux uniquement.")

    requests = []
    for capability in capabilities:
        from aurora_cli.capability_probe import evaluation_profile

        try:
            evaluation = evaluation_profile(capability)
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if evaluation.get("requires_fixture") and not fixture:
            raise click.ClickException(f"Le probe {capability} a besoin d'une référence : --fixture")
        if goal and not evaluation.get("accepts_prompt"):
            raise click.ClickException(f"Le probe {capability} n'évalue pas de prompt ; utilise --fixture")
        requests.append({
            "capability": capability,
            "required_checks": evaluation["required_checks"],
            "fixture": fixture,
            "goal": goal,
        })

    display.header(f"Exécution autonome : {', '.join(capabilities)}")
    report = run_autonomous(requests, researcher=researcher,
                            log=lambda message: display.hint(message))

    display.header("Bilan")
    if report["promotions"]:
        for capability, entry in report["promotions"].items():
            display.success(f"{capability} : {entry['engine']} — {entry['reason']}")
    else:
        display.hint("Aucune promotion.")
    for capability, reason in report["blocked"].items():
        display.hint(f"{capability} bloqué : {reason[:100]}")
    display.hint(report["reason"])
    display.hint(f"{len(report['passes'])} passe(s)")
    if receipt:
        Path(receipt).write_text(json.dumps(report, indent=2, ensure_ascii=False),
                                 encoding="utf-8")
        display.hint(f"Reçu : {receipt}")


@main.command(name="improve")
@click.option("--capability", required=True, help="Capability to re-evaluate (3d, image, ...)")
@click.option("--fixture", type=click.Path(exists=True, dir_okay=False),
              help="Image used as the 3D probe fixture")
@click.option("--artefact", type=click.Path(exists=True, dir_okay=False),
              help="Legacy fixture metadata; candidates always generate their own output")
@click.option("--no-research", is_flag=True, help="Only consider engines already installed")
@click.option("--limit", default=5, show_default=True, help="Research candidates per round")
@click.option("--goal", default="", help="Task prompt used to compare candidates")
def improve(capability, fixture, artefact, no_research, limit, goal):
    """Find, prove and promote the best engine for a capability, unattended.

    Runs the discover -> probe -> score -> promote cycle. Research is on by
    default; if the Hub is unreachable the loop falls back to what is installed
    and says so, rather than failing. Nothing is promoted without a passing
    probe, every decision is appended to evolution.log, and a capability with no
    proofable candidate is reported rather than guessed at.
    """
    from aurora_cli.capability_probe import evaluation_profile, run_probe
    from aurora_cli.engine_manager import AutonomousEngineManager
    from aurora_cli.evolution import EvolutionLoop, TaskSpec, load_policy

    researcher = None
    if not no_research:
        try:
            from aurora_cli.research import HuggingFaceResearcher

            researcher = HuggingFaceResearcher()
        except Exception as exc:
            display.hint(f"Recherche indisponible ({exc}) : moteurs locaux uniquement.")

    policy = load_policy()
    try:
        evaluation = evaluation_profile(capability, policy)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    target = Path(fixture or artefact) if fixture or artefact else None
    if evaluation.get("requires_fixture") and target is None:
        raise click.ClickException(f"Le probe {capability} a besoin d'une référence : --fixture")
    if goal and not evaluation.get("accepts_prompt"):
        raise click.ClickException(f"Le probe {capability} n'évalue pas de prompt ; utilise --fixture")
    task = TaskSpec(capability=capability, goal=goal,
                    required_checks=tuple(evaluation["required_checks"]), fixture=target,
                    metric=evaluation["metric"])
    policy.setdefault("discovery", {})["research_limit"] = limit
    loop = EvolutionLoop(AutonomousEngineManager(), researcher=researcher, policy=policy)
    kwargs = {"fixture": target}
    if goal:
        kwargs["prompt"] = goal
    result = loop.improve(task, attempt=lambda c: run_probe(capability, c, **kwargs))

    display.header(f"Capacité {capability}")
    if researcher is not None:
        for note in getattr(researcher, "notes", []):
            display.hint(note)
    current = loop.current(capability)
    if result["promoted"]:
        display.success(f"Moteur promu : {result['promoted']}")
        display.hint(result["reason"])
    else:
        display.hint("Aucun moteur promu.")
        display.hint(result["reason"])
    if current:
        display.hint(f"Actif : {current['engine']} (score {current['score']}) — {current['reason']}")
    display.hint(f"Journal : {loop.log.path}")


@main.command(name="research")
@click.option("--capability", required=True, help="Capability to search for")
@click.option("--limit", default=8, show_default=True, help="Candidates to list")
@click.option("--offline", is_flag=True, help="Use the packaged catalogue, no network")
def research(capability, limit, offline):
    """List engines worth trying for a capability, before running any probe.

    Cheap and read-only: it reports what the Hub offers, what was refused and
    why, and which of those have a runner implemented.
    """
    from aurora_cli.evolution import TaskSpec
    from aurora_cli.research import HuggingFaceResearcher, StubHubClient

    researcher = HuggingFaceResearcher(
        StubHubClient({}) if offline else None,
    )
    task = TaskSpec(capability=capability)
    candidates = researcher.candidates(task, limit=limit)
    display.header(f"Candidats {capability} ({len(candidates)})")
    for candidate in candidates:
        runner = candidate.adapter.get("runner", "aucun runner")
        display.print(f"  {candidate.spec:<44} [{runner}]")
        display.hint(f"    {candidate.evidence}")
    for note in researcher.notes:
        display.hint(note)
    if not candidates:
        display.hint("Aucun candidat. Ajoute un profil dans aurora_cli/policies/research.toml.")


@main.command(name="engine-list")
def engine_list():
    """List all engines/models managed by the autonomous engine manager."""
    from aurora_cli.engine_manager import AutonomousEngineManager

    mgr = AutonomousEngineManager()
    status = mgr.status()

    display.header(f"Moteurs gérés : {status['total_engines']} (actifs: {status['active']}, inactifs: {status['idle']})")
    display.hint(f"Taille totale : {status['total_size_mb']:.1f} MB")

    if not status["engines"]:
        display.hint("Aucun moteur installé. Utilise 'create-3d' pour installer à la demande.")
        return

    for eng in status["engines"]:
        status_icon = "●" if eng["in_use"] else "○"
        display.print(f"  {status_icon} {eng['name']} [{eng['capability']}] {eng['size_mb']:.1f} MB — {eng['source']}")
        display.hint(f"    Chemin : {eng['path']}")


@main.command(name="engine-status")
def engine_status():
    """Show detailed status of the autonomous engine manager."""
    from aurora_cli.engine_manager import AutonomousEngineManager

    mgr = AutonomousEngineManager()
    status = mgr.status()

    display.header("État du gestionnaire de moteurs autonome")
    display.print(f"  Total moteurs : {status['total_engines']}")
    display.print(f"  Actifs (protégés) : {status['active']}")
    display.print(f"  Inactifs (nettoyables) : {status['idle']}")
    display.print(f"  Taille totale : {status['total_size_mb']:.1f} MB")

    if status["engines"]:
        display.print("")
        for eng in status["engines"]:
            state = "● ACTIF" if eng["in_use"] else "○ INACTIF"
            display.print(f"  {eng['name']} [{eng['capability']}] — {state}")
            display.print(f"    Source: {eng['source']} | Taille: {eng['size_mb']:.1f} MB")
            display.print(f"    Chemin: {eng['path']}")


@main.command(name="engine-clean")
@click.argument("name", required=False)
@click.option("--all-idle", is_flag=True, help="Clean all idle engines (not in use)")
@click.option("--force", is_flag=True, help="Compatibility option; active engines remain protected")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt (still requires explicit intent)")
def engine_clean(name, all_idle, force, yes):
    """Clean up engines/models. REQUIRES explicit confirmation.

    Removes only idle installations owned by JOBIA.
    """
    from aurora_cli.engine_manager import AutonomousEngineManager

    mgr = AutonomousEngineManager()
    status = mgr.status()

    if name:
        # Clean specific engine
        target = mgr.registry.get(name)
        if not target:
            display.error(f"Moteur '{name}' non trouvé.")
            return
        if target.in_use:
            display.error(f"Moteur '{name}' est en cours d'utilisation et reste protégé.")
            return
        engines = [name]
    elif all_idle:
        # Clean all idle engines
        engines = [e["name"] for e in mgr.status()["engines"] if not e["in_use"]]
        if not engines:
            display.success("Aucun moteur inactif à nettoyer.")
            return
    else:
        display.error("Spécifiez un nom de moteur ou utilisez --all-idle.")
        return

    display.header(f"Nettoyage prévu : {len(engines)} moteur(s)")
    for name in engines:
        eng = mgr.registry.get(name)
        if eng:
            display.print(f"  • {eng.name} [{eng.capability}]")
            display.hint(f"    Chemin : {eng.install_path}")

    if not yes and not display.confirm("Confirmer la suppression de ces moteurs ?", default=False):
        display.hint("Annulé. Rien n'a été supprimé.")
        return

    cleaned = 0
    for name in engines:
        try:
            removed = mgr.cleanup(name, confirmed_by_user=True, force=force)
        except (PermissionError, RuntimeError, OSError) as exc:
            display.error(f"{name} : {exc}")
            continue
        if removed:
            display.success(f"Supprimé : {name}")
            cleaned += 1
        else:
            display.error(f"Échec nettoyage : {name}")

    if cleaned:
        display.success(f"Nettoyage terminé : {cleaned} moteur(s) supprimé(s).")
    else:
        display.warning("Aucun moteur n'a été nettoyé.")


@main.command()
def providers():
    """List every local runtime found on this machine."""
    from aurora_cli.core.discovery import scan

    result = scan(deep=True)
    if not result.providers:
        display.warning("Aucun runtime local détecté.")
        display.hint(
            "Le CLI cherche ollama, llama-server, lms, vllm, localai, koboldcpp, "
            "jan et llamafile dans le PATH et les emplacements habituels."
        )
        return
    display.providers_table(result.providers)


@main.command()
def scan_cmd():
    """Full machine scan: binaries, open ports, model files."""
    from aurora_cli.core.discovery import scan

    result = scan(deep=True)
    live = sum(1 for p in result.providers if p.healthy)
    display.hint(f"Fournisseurs : {len(result.providers)} ({live} joignable(s)) · "
                 f"Modèles : {result.total_models} · "
                 f"{result.scanned_files} fichier(s) sur {result.scanned_roots} racine(s) · "
                 f"{result.duration_ms:.0f} ms")
    display.hint("")
    display.providers_table(result.providers)
    if result.loose_models:
        display.hint("")
        display.models_table(result.loose_models)


@main.command(name="config")
@click.argument("key", required=False)
@click.argument("value", required=False)
@click.option("--check", "check_tunnel", is_flag=True, help="Tester l'URL du tunnel avant de l'enregistrer.")
def config_cmd(key, value, check_tunnel):
    """Show the configuration, set one key, or update/check the tunnel URL."""
    path = locations.config_file()
    if key and (
        key.startswith(("http://", "https://"))
        or ".trycloudflare.com" in key
        or key.lower() in ("auto", "discover", "live")
    ) and value is None:
        ok = _probe_and_configure_tunnel(key, check_only=check_tunnel)
        if not ok:
            raise click.exceptions.Exit(1)
        return
    if check_tunnel and key in (None, "server_url"):
        target = value if key == "server_url" and value else (key if key and key != "server_url" else "")
        ok = _probe_and_configure_tunnel(target, check_only=True)
        if not ok:
            raise click.exceptions.Exit(1)
        return
    if not key:
        data = config.load()
        for name in sorted(data):
            shown = "********" if config.is_secret(name) else data[name]
            display.kv(name, shown)
        display.hint("")
        display.hint(f"Fichier : {path}")
        return
    if value is None:
        current = config.get(key, None)
        if current is None:
            display.error(f"Clé inconnue : {key}")
        else:
            shown = "********" if config.is_secret(key) else current
            display.kv(key, shown)
        return
    if key == "server_url" and check_tunnel:
        ok = _probe_and_configure_tunnel(value, check_only=True)
        if not ok:
            raise click.exceptions.Exit(1)
        return
    config.set(key, value)
    if config.is_secret(key):
        display.success(f"{key} enregistré (masqué).")
    else:
        display.success(f"{key} = {value}")


@main.command()
@click.argument("model", required=False)
def chat(model):
    """Chat with a local model. Never contacts the bridge."""
    from aurora_cli.chat import run_local_chat

    # Exit non-zero when no local model could be served, so scripts can branch.
    if run_local_chat(model=model) != 0:
        raise SystemExit(1)


@main.command(name="env")
def env_cmd():
    """Show what the CLI detected about this terminal."""
    ctx = click.get_current_context().find_root()
    caps = ctx.obj["caps"]
    import dataclasses

    for name, value in sorted(dataclasses.asdict(caps).items()):
        display.kv(name, value)
    display.hint("")
    display.kv("Thème actif", ctx.obj["theme"].id)


@main.command()
@click.argument("name", required=True)
def preview(name):
    """Play the banner of a theme without saving it."""
    click.get_current_context().invoke(theme_preview, name=name)


# --- Remote surface kept from the original CLI ----------------------------

@main.group()
def agents():
    """Manage the bridge's agent registry."""


@agents.command(name="list")
def agents_list():
    """List agents known to the bridge."""
    client = _client()
    try:
        official = _require_remote_ok(client.agents_official())
        dynamic = _require_remote_ok(client.agents_dynamic())
        display.agents_table(official.get("agents", []), dynamic.get("agents", []))
    finally:
        client.close()


@agents.command(name="disable")
@click.argument("name")
def agents_disable(name):
    """Disable one agent on the bridge."""
    client = _client()
    try:
        _require_remote_ok(client.agent_disable(name))
        display.success(f"Agent désactivé : {name}")
    finally:
        client.close()


@agents.command(name="enable")
@click.argument("name")
def agents_enable(name):
    """Enable one official agent on the bridge."""
    client = _client()
    try:
        _require_remote_ok(client.agent_enable(name))
        display.success(f"Agent activé : {name}")
    finally:
        client.close()


@agents.command(name="inspect")
@click.argument("name")
@click.option("--json", "as_json", is_flag=True)
def agents_inspect(name, as_json):
    """Show the role, permissions, tools, and verification contract of an agent."""
    client = _client()
    try:
        official = _require_remote_ok(client.agents_official()).get("agents", [])
        dynamic = _require_remote_ok(client.agents_dynamic()).get("agents", [])
    finally:
        client.close()
    target = next((a for a in official + dynamic if a.get("name") == name or a.get("id") == name), None)
    if not target:
        raise click.ClickException(f"Agent introuvable : {name}")
    if as_json:
        click.echo(json.dumps(target, ensure_ascii=False, indent=2))
        return
    display.header(f"Agent : {target.get('name', name)}")
    for field in ("id", "domain", "permissions", "model", "enabled", "type", "verification_focus"):
        if field in target and target[field] not in (None, ""):
            display.kv(field, target[field])
    tools = target.get("preferred_tools") or target.get("tools") or []
    if tools:
        display.kv("outils", ", ".join(str(t) for t in tools))
    if target.get("role"):
        display.print(f"  Rôle : {target['role']}")


@agents.command(name="create")
@click.argument("name")
@click.option("--role", required=True, help="Engineering role and system instructions for the agent.")
@click.option("--model", default="", help="Server model (defaults to bridge model).")
@click.option("--permissions", default="STANDARD", type=click.Choice(config.PERMISSION_LEVELS, case_sensitive=False))
@click.option("--tool", "tools", multiple=True, help="Allowed tool name (repeatable).")
@click.option("--save", "save_agent", is_flag=True, help="Persist agent as saved so missions can spawn it by name.")
def agents_create(name, role, model, permissions, tools, save_agent):
    """Create a dynamic agent on the bridge (and optionally save it for missions)."""
    client = _client()
    try:
        payload = {
            "name": name,
            "role": role,
            "system_prompt": role,
            "permissions": permissions.upper(),
            "tools": list(tools),
        }
        if model:
            payload["model"] = model
        created = _require_remote_ok(client.agent_dynamic_create(**payload))
        agent = created.get("agent", {})
        agent_id = agent.get("id", "")
        if save_agent and agent_id:
            saved = _require_remote_ok(client.agent_dynamic_save(agent_id))
            agent = saved.get("agent", agent)
        display.success(f"Agent créé : {agent.get('name', name)} ({agent.get('id', 'id inconnu')})")
    finally:
        client.close()


@agents.command(name="delete")
@click.argument("agent_id")
def agents_delete(agent_id):
    """Delete a dynamic agent from the bridge."""
    client = _client()
    try:
        _require_remote_ok(client.agent_dynamic_delete(agent_id))
        display.success(f"Agent dynamique supprimé : {agent_id}")
    finally:
        client.close()


@main.group()
def mcp():
    """Manage the bridge's MCP servers."""


@mcp.command(name="list")
def mcp_list():
    """List MCP servers and their tools."""
    client = _client()
    try:
        servers = _require_remote_ok(client.mcp_list())
        tools = _require_remote_ok(client.mcp_tools())
        display.mcp_table(servers.get("servers", []), tools.get("tools", []))
    finally:
        client.close()


@mcp.command(name="tools")
@click.option("--workspace", default="", help="Server workspace to inspect for MCP configurations.")
@click.option("--json", "as_json", is_flag=True)
def mcp_tools_cmd(workspace, as_json):
    """Probe MCP servers and list their live tools and schemas."""
    client = _client()
    try:
        result = _require_remote_ok(client.mcp_tools(workspace=workspace))
    finally:
        client.close()
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if not result.get("tools"):
        display.hint("Aucun outil MCP disponible.")
    for tool in result.get("tools", []):
        display.kv(f"{tool.get('server', '?')}:{tool.get('name', '?')}", tool.get("description", ""))
    for err in result.get("errors", []):
        display.warning(f"{err.get('server', '?')} : {err.get('error', 'erreur')}")


@mcp.command(name="call")
@click.argument("server")
@click.argument("tool")
@click.option("--arg", "kv_args", multiple=True, help="Tool argument in key=value format (repeatable).")
@click.option("--json-args", default="", help="JSON object of arguments.")
@click.option("--workspace", default="", help="Server workspace context.")
@click.option("--timeout", "timeout_seconds", type=click.FloatRange(1, 180), default=None, help="Explicit MCP execution budget, up to 180 seconds.")
def mcp_call_cmd(server, tool, kv_args, json_args, workspace, timeout_seconds):
    """Invoke a tool on a bridge MCP server and print the result."""
    arguments = {}
    if json_args:
        try:
            parsed = json.loads(json_args)
            if not isinstance(parsed, dict):
                raise ValueError("JSON arguments must be an object")
            arguments.update(parsed)
        except ValueError as exc:
            raise click.ClickException(f"Arguments JSON invalides : {exc}") from exc
    for item in kv_args:
        if "=" not in item:
            raise click.ClickException(f"Argument invalide '{item}' (attendu clé=valeur).")
        k, v = item.split("=", 1)
        try:
            arguments[k] = json.loads(v)
        except ValueError:
            arguments[k] = v
    client = _client()
    try:
        options = {"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}
        result = _require_remote_ok(client.mcp_call(server, tool, arguments=arguments, workspace=workspace, **options))
    finally:
        client.close()
    click.echo(json.dumps(result.get("result", result), ensure_ascii=False, indent=2))


from aurora_cli.mcp_commands import register_mcp_commands
register_mcp_commands(mcp, lambda: _client(), lambda result: _require_remote_ok(result))


@main.group()
def skills():
    """Manage the bridge's skills."""


@skills.command(name="list")
def skills_list():
    """List skills exposed by the bridge."""
    client = _client()
    try:
        result = _require_remote_ok(client.skills_list())
        display.skills_table(result.get("skills", []))
    finally:
        client.close()


@skills.command(name="read")
@click.argument("name")
@click.option("--workspace", default="", help="Server workspace to search.")
def skills_read_cmd(name, workspace):
    """Read the full SKILL.md instructions for a bridge skill."""
    client = _client()
    try:
        result = _require_remote_ok(client.skills_read(name, workspace=workspace))
    finally:
        client.close()
    if display.view.caps.is_tty:
        display.print(display.view.markdown(result.get('content', ''), title=name))
    else:
        display.view.stream(result.get('content', '')+'\n')


@skills.command(name="create")
@click.argument("name")
@click.option("--description", required=True, help="Short description of when to use this skill.")
@click.option("--instructions", default="", help="Markdown body of the skill.")
@click.option("--level", default="user", type=click.Choice(["user", "project"]))
@click.option("--trigger", "triggers", multiple=True, help="Trigger keyword (repeatable).")
@click.option("--workspace", default="", help="Target project workspace on the bridge.")
def skills_create_cmd(name, description, instructions, level, triggers, workspace):
    """Create a reusable skill on the bridge."""
    client = _client()
    try:
        result = _require_remote_ok(client.skills_create(
            name,
            description=description,
            level=level,
            triggers=list(triggers),
            instructions=instructions,
            workspace=workspace,
        ))
        display.success(f"Skill créé : {result.get('file', name)}")
    finally:
        client.close()


@skills.command(name="discover")
@click.option("--workspace", default="", help="Server workspace to scan.")
@click.option("--json", "as_json", is_flag=True)
def skills_discover_cmd(workspace, as_json):
    """Discover skills across project, user, and global bridge paths."""
    client = _client()
    try:
        result = _require_remote_ok(client.skills_discover(workspace=workspace))
    finally:
        client.close()
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    display.skills_table(result.get("skills", []))


def _require_remote_ok(result: dict) -> dict:
    if not result.get("ok"):
        raise click.ClickException(result.get("error") or "Le bridge n'a pas confirmé l'opération.")
    return result


@main.command(name="prepare")
@click.argument("request")
@click.option("--yes", is_flag=True, help="Autoriser les téléchargements du plan.")
def prepare_cmd(request, yes):
    """Détecter puis installer les modèles manquants pour une demande."""
    from aurora_cli.workspace import prepare
    if not prepare(request, yes=yes):
        raise click.ClickException("Préparation incomplète ; voir le diagnostic ci-dessus.")


@main.command(name="source")
@click.argument("path")
def source_cmd(path):
    """Récupérer un seul fichier de référence du PC fixe, sans l'exécuter."""
    from aurora_cli.core.upstream import fetch_source
    try:
        target = fetch_source(path)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    display.success(f'Fichier reçu : {target}')


@main.command(name="apps")
def apps_cmd():
    """Lister les applications et leur consommation mémoire."""
    from aurora_cli.core.apps import show_apps
    show_apps()


@main.command(name="close")
@click.argument("pid", type=int)
def close_cmd(pid):
    """Demander l'arrêt d'un processus précis, après confirmation."""
    from aurora_cli.core.apps import close_app
    try:
        close_app(pid)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc


@main.command(name='choose')
@click.argument('role')
@click.option('--install', 'install_model', is_flag=True, help='Préparer la recette sélectionnée, sans supprimer les autres modèles.')
@click.option('--json', 'as_json', is_flag=True, help='Afficher les choix et les motifs de rejet en JSON.')
def choose_cmd(role, install_model, as_json):
    """Expliquer la sélection compatible pour n’importe quel rôle du catalogue."""
    from .core.model_selection import choices
    from .core.agents import get
    from .core.pipeline import ensure_model
    import json
    try:
        options, rejected = choices(role, require_textures=role == '3d')
        result = {'role': role, 'selected': options[0].to_dict() if options else None,
                  'candidates': [choice.to_dict() for choice in options], 'rejected': rejected}
        if install_model:
            if not options:
                raise RuntimeError('Aucune recette compatible à installer.')
            choice = options[0]
            prepared = ensure_model(choice.artifact.ref, get(role).capability)
            if prepared is None:
                raise RuntimeError('Aucun runtime préparé ; les poids seuls ne suffisent pas.')
            result['prepared'] = {'root': str(prepared[0]), 'python': str(prepared[1])}
        if as_json:
            click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        elif options:
            display.info(f'{role} : {options[0].artifact.ref} · {options[0].runner_id}')
            display.hint('Préférence du catalogue, pas preuve de qualité maximale. --json détaille les rejets.')
            if options[0].artifact.note:
                display.hint(options[0].artifact.note)
        else:
            display.warning(f'Aucune recette compatible pour {role}. {rejected}')
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc


@main.command(name='audio')
@click.option('--text', help='Texte à prononcer en français (MMS : licence non commerciale).')
@click.option('--input', 'source', type=click.Path(exists=True, dir_okay=False, path_type=Path), help='Audio à transcrire.')
@click.option('--output', type=click.Path(path_type=Path), help='Nouveau fichier WAV ou JSON ; aucun écrasement.')
@click.option('--model', help='Modèle explicite, sinon sélection adaptée à la machine.')
def audio_cmd(text, source, output, model):
    """Synthèse vocale ou transcription locale, avec un moteur adapté à la tâche."""
    from .core.audio import generate
    if text is not None:
        display.hint('MMS français : licence CC-BY-NC-4.0, narration sans clonage.')
    try:
        target = generate(text=text, source=source, output=output, model=model)
        display.success(f'Audio traité : {target}')
        display.hint('Structure contrôlée ; intelligibilité et exactitude sémantique à vérifier.')
    except (ValueError, RuntimeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc


from .print_export import export3d, view3d
main.add_command(export3d)
main.add_command(view3d)

if __name__ == "__main__":
    main()
