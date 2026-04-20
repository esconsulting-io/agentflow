"""`agentflow` CLI.

Single Typer app with sub-apps for `login`, `profiles`, `agents`,
`conversations`, `tools`, `chat`, and `approvals`. Profiles are persisted to
`~/.agentflow/credentials.toml`. Optional dependencies (`typer`, `rich`) are
declared under the `cli` extra in `pyproject.toml`.

Usage:

    agentflow login --endpoint https://api.useagentflow.co --profile prod
    agentflow agents list                       # discover the agent's UUID
    agentflow chat <agent-uuid>
    agentflow approvals respond <id> --decide approve
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import sys
import time
import tomllib
from typing import Any
import webbrowser

import httpx
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm, Prompt
from rich.table import Table
import typer

from agentflow import errors
from agentflow._auth import (
    DEFAULT_AUDIENCE,
    DEFAULT_AUTH0_DOMAIN,
    DEFAULT_CLI_CLIENT_ID_ENV,
    DEFAULT_CREDENTIALS_PATH,
    DevBypass,
    M2MClientCredentials,
    Profile,
    UserBearer,
    load_profile,
)
from agentflow._client import AgentFlow
from agentflow.events import (
    ApprovalRequired,
    ErrorEvent,
    Event,
    FinalResponse,
    SubAgentStarted,
    TextDelta,
    ToolCallStarted,
)

console = Console()
app = typer.Typer(help="AgentFlow CLI", no_args_is_help=True)
profiles_app = typer.Typer(help="Manage credential profiles")
agents_app = typer.Typer(help="Manage and run agents")
conversations_app = typer.Typer(help="List and inspect conversations")
tools_app = typer.Typer(help="List tools registered on an agent")
approvals_app = typer.Typer(help="List and respond to pending approvals")
app.add_typer(profiles_app, name="profiles")
app.add_typer(agents_app, name="agents")
app.add_typer(conversations_app, name="conversations")
app.add_typer(tools_app, name="tools")
app.add_typer(approvals_app, name="approvals")


PROFILE_OPTION = typer.Option(
    None,
    "--profile",
    "-p",
    envvar="AGENTFLOW_PROFILE",
    help="Profile name in credentials.toml (default: 'default').",
)


# ---------------------------------------------------------------------------
# Credential storage
# ---------------------------------------------------------------------------


def _read_credentials(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"profiles": {}}
    raw = tomllib.loads(path.read_text())
    raw.setdefault("profiles", {})
    return raw


def _write_credentials(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    profiles = data.get("profiles", {})
    for name, cfg in sorted(profiles.items()):
        lines.append(f"[profiles.{name}]")
        for key in sorted(cfg):
            value = cfg[key]
            lines.append(f"{key} = {_toml_value(value)}")
        lines.append("")
    path.write_text("\n".join(lines).rstrip() + "\n")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    return json.dumps(str(value))


def _load_client(profile_name: str | None) -> AgentFlow:
    name = profile_name or "default"
    try:
        profile = load_profile(name)
    except FileNotFoundError as exc:
        raise typer.BadParameter(
            f"No credentials file at {DEFAULT_CREDENTIALS_PATH}. Run `agentflow login` first."
        ) from exc
    except KeyError as exc:
        raise typer.BadParameter(
            f"Profile '{name}' not found. Run `agentflow profiles list` to see what's saved."
        ) from exc
    return AgentFlow(endpoint=profile.endpoint, strategy=profile.strategy)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


@app.command("login")
def login(  # noqa: PLR0913
    profile: str = typer.Option("default", "--profile", "-p", help="Profile to write to."),
    endpoint: str = typer.Option(..., "--endpoint", "-e", help="AgentFlow API endpoint URL."),
    method: str = typer.Option(
        "device",
        "--method",
        "-m",
        help="Auth method: 'device' (browser), 'm2m' (client credentials), 'dev' (no auth).",
    ),
    client_id: str | None = typer.Option(
        None,
        "--client-id",
        envvar=DEFAULT_CLI_CLIENT_ID_ENV,
        help="Auth0 client_id (required for 'device' and 'm2m').",
    ),
    audience: str = typer.Option(DEFAULT_AUDIENCE, "--audience", help="Auth0 API audience."),
    auth0_domain: str = typer.Option(DEFAULT_AUTH0_DOMAIN, "--auth0-domain", help="Auth0 tenant domain."),
) -> None:
    """Authenticate and save a profile to `~/.agentflow/credentials.toml`."""
    if method == "device":
        if not client_id:
            raise typer.BadParameter("--client-id (or AGENTFLOW_CLI_CLIENT_ID) is required for 'device' login.")
        cfg = asyncio.run(_device_login(client_id=client_id, audience=audience, auth0_domain=auth0_domain))
        cfg["endpoint"] = endpoint
    elif method == "m2m":
        if not client_id:
            client_id = Prompt.ask("Auth0 client_id")
        client_secret = Prompt.ask("Auth0 client_secret", password=True)
        tenant = Prompt.ask("Tenant id (snc-tenant)")
        on_behalf_of = Prompt.ask("Acting user id (snc-userid)")
        cfg = {
            "endpoint": endpoint,
            "strategy": "m2m",
            "client_id": client_id,
            "client_secret": client_secret,
            "tenant": tenant,
            "on_behalf_of": on_behalf_of,
            "audience": audience,
        }
    elif method == "dev":
        cfg = {"endpoint": endpoint, "strategy": "dev"}
    else:
        raise typer.BadParameter(f"Unknown --method '{method}' (expected device/m2m/dev).")

    path = DEFAULT_CREDENTIALS_PATH
    creds = _read_credentials(path)
    creds["profiles"][profile] = cfg
    _write_credentials(path, creds)
    console.print(f"[green]Saved profile '{profile}'[/green] to {path}")


async def _device_login(
    *,
    client_id: str,
    audience: str,
    auth0_domain: str,
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0) as http:
        try:
            response = await http.post(
                f"https://{auth0_domain}/oauth/device/code",
                data={
                    "client_id": client_id,
                    "audience": audience,
                    "scope": "openid profile email offline_access",
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise typer.BadParameter(
                f"Auth0 device-code request failed ({exc.response.status_code}): {exc.response.text}"
            ) from exc
        except httpx.HTTPError as exc:
            raise typer.BadParameter(f"Auth0 device-code request failed: {exc}") from exc
        device = response.json()

    verification_url = device.get("verification_uri_complete") or device["verification_uri"]
    console.print(
        Panel(
            f"Open this URL in your browser:\n\n[bold cyan]{verification_url}[/bold cyan]\n\n"
            f"User code: [bold]{device['user_code']}[/bold]",
            title="Auth0 Device Login",
            border_style="cyan",
        )
    )
    webbrowser.open(verification_url)

    interval = float(device.get("interval", 5))
    deadline = time.time() + float(device["expires_in"])
    async with httpx.AsyncClient(timeout=15.0) as http:
        while time.time() < deadline:
            await asyncio.sleep(interval)
            try:
                response = await http.post(
                    f"https://{auth0_domain}/oauth/token",
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "device_code": device["device_code"],
                        "client_id": client_id,
                    },
                )
            except httpx.HTTPError as exc:
                raise typer.BadParameter(f"Auth0 token poll failed: {exc}") from exc
            if response.status_code == 200:
                token = response.json()
                cfg: dict[str, Any] = {
                    "strategy": "user",
                    "api_key": token["access_token"],
                    "client_id": client_id,
                }
                if refresh := token.get("refresh_token"):
                    cfg["refresh_token"] = refresh
                return cfg
            payload = response.json()
            error = payload.get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5
                continue
            raise typer.BadParameter(f"Auth0 login failed: {payload.get('error_description', error or payload)}")
    raise typer.BadParameter("Device login timed out before the user authorized.")


@app.command("logout")
def logout(
    profile: str = typer.Option("default", "--profile", "-p"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Remove a profile from `~/.agentflow/credentials.toml`."""
    path = DEFAULT_CREDENTIALS_PATH
    creds = _read_credentials(path)
    if profile not in creds["profiles"]:
        console.print(f"[yellow]Profile '{profile}' is not saved.[/yellow]")
        return
    if not yes and not Confirm.ask(f"Remove profile '{profile}' from {path}?", default=False):
        raise typer.Abort()
    del creds["profiles"][profile]
    _write_credentials(path, creds)
    console.print(f"[green]Removed profile '{profile}'[/green]")


@app.command("whoami")
def whoami(profile: str | None = PROFILE_OPTION) -> None:
    """Show the current profile's endpoint and auth principal."""
    loaded = load_profile(profile or "default")
    console.print(_describe_profile(loaded))


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


@profiles_app.command("list")
def profiles_list() -> None:
    """List every profile in `~/.agentflow/credentials.toml`."""
    path = DEFAULT_CREDENTIALS_PATH
    creds = _read_credentials(path)
    table = Table(title=f"Profiles in {path}")
    table.add_column("Name", style="cyan")
    table.add_column("Endpoint")
    table.add_column("Strategy")
    table.add_column("Tenant")
    for name, cfg in sorted(creds["profiles"].items()):
        table.add_row(
            name,
            cfg.get("endpoint", "—"),
            cfg.get("strategy", "user"),
            cfg.get("tenant", "—"),
        )
    console.print(table)


@profiles_app.command("show")
def profiles_show(name: str) -> None:
    """Print a single profile (with secrets masked)."""
    creds = _read_credentials(DEFAULT_CREDENTIALS_PATH)
    cfg = creds["profiles"].get(name)
    if cfg is None:
        raise typer.BadParameter(f"Profile '{name}' not found.")
    masked = {k: ("***" if "secret" in k or "token" in k or k == "api_key" else v) for k, v in cfg.items()}
    console.print_json(data=masked)


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


@agents_app.command("list")
def agents_list(profile: str | None = PROFILE_OPTION) -> None:
    """List every agent in the tenant."""
    with _load_client(profile) as client:
        agents = client.agents.list()
    table = Table(title="Agents")
    table.add_column("Name", style="cyan")
    table.add_column("ID")
    table.add_column("Description")
    for agent in agents:
        table.add_row(agent.name, agent.id, (agent.description or "")[:60])
    console.print(table)


@agents_app.command("get")
def agents_get(agent_id: str, profile: str | None = PROFILE_OPTION) -> None:
    """Print one agent's full config (by UUID)."""
    with _load_client(profile) as client:
        agent = client.agents.retrieve(agent_id)
    console.print_json(data=agent.model_dump(mode="json"))


@agents_app.command("run")
def agents_run(
    agent_id: str,
    message: str = typer.Argument(..., help="The user message."),
    profile: str | None = PROFILE_OPTION,
    stream: bool = typer.Option(True, "--stream/--no-stream", help="Stream events as they arrive."),
) -> None:
    """Run a single-turn agent (by UUID) and print the response."""
    with _load_client(profile) as client:
        if stream:
            for event in client.agents.stream(agent=agent_id, message=message):
                _print_event(event)
        else:
            result = client.agents.run(agent=agent_id, message=message)
            console.print(Markdown(result.text or ""))


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@tools_app.command("list")
def tools_list(agent_id: str, profile: str | None = PROFILE_OPTION) -> None:
    """List the tools registered against an agent (by UUID)."""
    with _load_client(profile) as client:
        tools = client.agents.tools.list(agent_id)
    table = Table(title=f"Tools on {agent_id}")
    table.add_column("Name", style="cyan")
    table.add_column("ID")
    table.add_column("Group")
    table.add_column("Approval")
    for tool in tools:
        table.add_row(
            tool.name,
            tool.id,
            tool.group or "—",
            "yes" if tool.requires_approval else "no",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


@conversations_app.command("list")
def conversations_list(
    agent: str | None = typer.Option(None, "--agent", "-a", help="Filter by agent id."),
    limit: int = typer.Option(20, "--limit", "-n"),
    profile: str | None = PROFILE_OPTION,
) -> None:
    """List recent conversations for the current tenant."""
    with _load_client(profile) as client:
        page = client.conversations.list(agent=agent, limit=limit)
    table = Table(title=f"Conversations (showing {len(page.conversations)} of {page.total})")
    table.add_column("ID", style="cyan")
    table.add_column("Agent")
    table.add_column("Title")
    table.add_column("Updated")
    for conv in page.conversations:
        table.add_row(
            conv.id,
            conv.agent_id or "—",
            (conv.title or "")[:50],
            conv.updated_at.isoformat() if conv.updated_at else "—",
        )
    console.print(table)


@conversations_app.command("get")
def conversations_get(conversation_id: str, profile: str | None = PROFILE_OPTION) -> None:
    """Print a conversation's full message history."""
    with _load_client(profile) as client:
        detail = client.conversations.detail(conversation_id)
    console.print(_describe_conversation(detail))
    for message in detail.messages:
        _print_message(message)


@conversations_app.command("delete")
def conversations_delete(
    conversation_id: str,
    profile: str | None = PROFILE_OPTION,
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
) -> None:
    """Delete a conversation."""
    if not yes and not Confirm.ask(f"Delete conversation {conversation_id}?", default=False):
        raise typer.Abort()
    with _load_client(profile) as client:
        client.conversations.delete(conversation_id)
    console.print(f"[green]Deleted {conversation_id}[/green]")


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------


@approvals_app.command("list")
def approvals_list(profile: str | None = PROFILE_OPTION) -> None:
    """List pending approvals for the current tenant."""
    with _load_client(profile) as client:
        page = client.approvals.list()
    table = Table(title="Pending Approvals")
    table.add_column("ID", style="cyan")
    table.add_column("Tool")
    table.add_column("Conversation")
    table.add_column("Created")
    for item in page.approvals:
        table.add_row(
            item.id,
            item.tool_name,
            item.conversation_id or "—",
            item.timestamp.isoformat() if item.timestamp else "—",
        )
    console.print(table)


@approvals_app.command("respond")
def approvals_respond(
    approval_id: str,
    decide: str = typer.Option(..., "--decide", help="approve | deny"),
    reason: str | None = typer.Option(None, "--reason", help="Optional reason."),
    profile: str | None = PROFILE_OPTION,
) -> None:
    """Approve or deny a pending tool call."""
    decision = {"approve": "approved", "deny": "denied"}.get(decide)
    if decision is None:
        raise typer.BadParameter("--decide must be approve or deny")
    with _load_client(profile) as client:
        client.approvals.respond(approval_id, decision=decision, reason=reason)
    console.print(f"[green]Approval {approval_id}: {decision}[/green]")


# ---------------------------------------------------------------------------
# Chat REPL
# ---------------------------------------------------------------------------


@app.command("chat")
def chat(
    agent_id: str,
    profile: str | None = PROFILE_OPTION,
    conversation_id: str | None = typer.Option(None, "--conversation", "-c", help="Resume an existing conversation."),
) -> None:
    """Interactive chat REPL against an agent (by UUID; Ctrl-D to exit)."""
    with _load_client(profile) as client:
        if conversation_id:
            conv = client.conversations.retrieve(conversation_id)
        else:
            conv = client.conversations.create(agent=agent_id)
        console.print(
            Panel(
                f"Chatting with [bold]{agent_id}[/bold]   conversation_id=[cyan]{conv.id}[/cyan]\n"
                "Type a message and press Enter. Ctrl-D to exit.",
                border_style="cyan",
            )
        )
        while True:
            try:
                user = Prompt.ask("[bold green]you[/bold green]")
            except (EOFError, KeyboardInterrupt):
                console.print()
                return
            if not user.strip():
                continue
            console.print("[bold magenta]agent[/bold magenta]: ", end="")
            buffer: list[str] = []
            with Live(refresh_per_second=20, console=console) as live:
                for event in conv.stream(user):
                    if isinstance(event, TextDelta):
                        buffer.append(event.text)
                        live.update(Markdown("".join(buffer)))
                    elif isinstance(event, ToolCallStarted):
                        console.print(f"\n[dim]→ tool {event.name}({_short(event.arguments)})[/dim]")
                    elif isinstance(event, ApprovalRequired):
                        console.print(f"\n[yellow]approval required: {event.tool} (id={event.approval_id})[/yellow]")
                    elif isinstance(event, ErrorEvent):
                        console.print(f"\n[red]error: {event.message}[/red]")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _describe_profile(profile: Profile) -> Panel:
    lines = [f"endpoint: [cyan]{profile.endpoint}[/cyan]"]
    strategy = profile.strategy
    if isinstance(strategy, UserBearer):
        lines.append("strategy: user")
        if strategy.refresh_token:
            lines.append("refresh_token: [dim]present[/dim]")
    elif isinstance(strategy, M2MClientCredentials):
        lines.append("strategy: m2m")
        lines.append(f"tenant: {strategy.tenant}")
        lines.append(f"on_behalf_of: {strategy.on_behalf_of}")
    elif isinstance(strategy, DevBypass):
        lines.append("strategy: dev (no auth header)")
    return Panel("\n".join(lines), title=f"Profile: {profile.name}")


def _describe_conversation(detail: Any) -> Panel:
    return Panel(
        f"agent_id: [cyan]{detail.agent_id or '—'}[/cyan]\n"
        f"title: {detail.title or '—'}\n"
        f"messages: {len(detail.messages)}",
        title=f"Conversation {detail.id}",
        border_style="cyan",
    )


def _print_message(message: Any) -> None:
    role = message.role.upper()
    color = {"USER": "green", "ASSISTANT": "magenta", "SYSTEM": "yellow"}.get(role, "white")
    console.print(f"[bold {color}]{role}[/bold {color}]: {message.content}")


def _print_event(event: Event) -> None:
    if isinstance(event, TextDelta):
        console.print(event.text, end="")
    elif isinstance(event, ToolCallStarted):
        console.print(f"\n[dim]→ tool {event.name}({_short(event.arguments)})[/dim]")
    elif isinstance(event, SubAgentStarted):
        console.print(f"\n[dim]→ sub-agent {event.subagent}[/dim]")
    elif isinstance(event, ApprovalRequired):
        console.print(f"\n[yellow]approval required: {event.tool} (id={event.approval_id})[/yellow]")
    elif isinstance(event, ErrorEvent):
        console.print(f"\n[red]error: {event.message}[/red]")
    elif isinstance(event, FinalResponse):
        console.print()


def _short(value: Any, limit: int = 60) -> str:
    text = json.dumps(value, default=str) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[: limit - 1] + "…"


def main() -> None:
    """Entry point used by the `agentflow` console script."""
    try:
        app()
    except errors.AgentFlowError as exc:
        console.print(f"[red]Error:[/red] {exc.message}")
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
