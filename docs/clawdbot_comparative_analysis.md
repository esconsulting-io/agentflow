# Clawdbot vs Agentflow: Comparative Analysis and Implementation Recommendations

## Executive Summary

This document provides a detailed technical analysis of Clawdbot's architecture and implementation patterns, comparing them with Agentflow's current design. The goal is to identify specific features and patterns worth adopting or adapting for Agentflow.

---

## 1. Gateway WebSocket Protocol

### Clawdbot Implementation

Clawdbot uses a single WebSocket control plane for all client communication. Key features:

**Protocol Structure:**
```json
// Request
{ "type": "req", "id": "...", "method": "connect", "params": {...} }

// Response
{ "type": "res", "id": "...", "ok": true, "payload": {...} }

// Server-Push Event
{ "type": "event", "event": "agent", "payload": {...}, "seq": 123 }
```

**Key Patterns:**
- **Mandatory handshake**: First frame must be `connect` request
- **Idempotency keys**: Required for side-effecting methods (`send`, `agent`)
- **Protocol versioning**: `minProtocol`/`maxProtocol` in connect for compatibility
- **Device identity + pairing**: Device fingerprint with signature verification
- **Roles + Scopes**: `operator` vs `node` roles with granular scope permissions
- **TypeBox schemas**: Schema-first API definition with code generation

**Presence System:**
- Real-time presence tracking per device/session
- `system-presence` returns entries keyed by device identity
- Entries include `deviceId`, `roles`, `scopes` for UI display

### Agentflow Current State

- HTTP/SSE for streaming (one-directional)
- No persistent connection or bidirectional communication
- No built-in presence system

### Recommendations for Agentflow

**High Value - Consider Implementing:**

1. **Add WebSocket Gateway** alongside HTTP for:
   - Real-time agent status updates
   - Typing indicators during execution
   - Presence tracking for multi-user scenarios
   - Bidirectional tool approval requests

2. **Adopt idempotency pattern** for agent execution endpoints:
   ```python
   @router.post("/agents/{agent_id}/execute")
   async def execute(agent_id: str, idempotency_key: str = Header(None)):
       if idempotency_key and await check_idempotency(idempotency_key):
           return await get_cached_response(idempotency_key)
       # ... execute
   ```

3. **Add presence tracking** to conversation service for "agent thinking" indicators

---

## 2. Model Failover and Auth Rotation

### Clawdbot Implementation

Sophisticated multi-stage failover system:

**Stage 1 - Auth Profile Rotation:**
- Multiple auth profiles per provider (OAuth + API keys)
- Round-robin order: OAuth profiles before API keys
- Usage tracking with `lastUsed` timestamps
- Session stickiness: Pin profile per session for cache warmth

**Cooldown System:**
```json
{
  "usageStats": {
    "provider:profile": {
      "lastUsed": 1736160000000,
      "cooldownUntil": 1736160600000,
      "errorCount": 2
    }
  }
}
```

- Exponential backoff: 1m → 5m → 25m → 1h (cap)
- Billing failures: Longer disable (5h → 24h cap)
- State persisted to `auth-profiles.json`

**Stage 2 - Model Fallback:**
- `agents.defaults.model.fallbacks` chain
- Only triggered after all profiles for a provider fail

**Configuration Example:**
```json
{
  "auth": {
    "order": { "anthropic": ["anthropic:oauth", "anthropic:api"] }
  },
  "agents": {
    "defaults": {
      "model": {
        "primary": "anthropic/claude-opus-4-5",
        "fallbacks": ["anthropic/claude-sonnet-4", "openai/gpt-4.5-preview"]
      }
    }
  }
}
```

### Agentflow Current State

- LiteLLM with basic retry
- Single API key per provider
- No OAuth subscription support
- No persistent cooldown tracking

### Recommendations for Agentflow

**High Priority:**

1. **Add Model Fallback Configuration** to agent settings:
   ```python
   class AgentModelConfig(BaseModel):
       primary: str
       fallbacks: List[str] = []
       cooldown_minutes: int = 5
   ```

2. **Implement Cooldown Tracking** in database:
   ```sql
   CREATE TABLE model_provider_status (
       provider VARCHAR(50),
       profile_id VARCHAR(100),
       cooldown_until TIMESTAMP,
       error_count INT,
       last_used TIMESTAMP,
       disabled_reason VARCHAR(50)
   );
   ```

3. **Add Per-Tenant Auth Profile Support**:
   - Store multiple API keys/OAuth tokens per provider per tenant
   - Rotate through on rate limit errors

---

## 3. Session Pruning and Context Management

### Clawdbot Implementation

**Cache-Aware Pruning:**
- Pruning tied to Anthropic's prompt cache TTL (default 5m)
- Only runs when last LLM call is older than TTL
- Preserves cache benefits for active sessions

**What Gets Pruned:**
- Only `toolResult` messages (user/assistant never modified)
- Tool results with images are never pruned
- Last N assistant messages protected (`keepLastAssistants: 3`)

**Two-Stage Pruning:**
1. **Soft-trim**: Large tool results get head + tail + "..."
   - `maxChars: 4000`, `headChars: 1500`, `tailChars: 1500`
   - Minimum threshold: `minPrunableToolChars: 50000`

2. **Hard-clear**: Complete replacement with placeholder
   - `"[Old tool result content cleared]"`

**Configuration:**
```json
{
  "agent": {
    "contextPruning": {
      "mode": "cache-ttl",
      "ttl": "5m",
      "keepLastAssistants": 3,
      "softTrimRatio": 0.3,
      "hardClearRatio": 0.5,
      "tools": {
        "allow": ["exec", "read"],
        "deny": ["*image*"]
      }
    }
  }
}
```

### Agentflow Current State

- Token limits with summarization
- No selective tool result pruning
- No cache-aware optimization

### Recommendations for Agentflow

**High Priority:**

1. **Implement Tool Result Pruning** in conversation manager:
   ```python
   def prune_tool_results(messages: List[Message], config: PruningConfig) -> List[Message]:
       protected_cutoff = find_last_n_assistants(messages, config.keep_last_assistants)
       for msg in messages:
           if msg.role == "tool" and msg.timestamp < protected_cutoff:
               if len(msg.content) > config.soft_trim_threshold:
                   msg.content = soft_trim(msg.content, config)
               elif should_hard_clear(msg, config):
                   msg.content = "[Tool result cleared]"
       return messages
   ```

2. **Add Tool-Specific Pruning Rules**:
   - Allow/deny patterns for which tools can be pruned
   - Preserve image content in tool results

---

## 4. Cron Jobs and Automation

### Clawdbot Implementation

**Job Structure:**
- Persistent storage: `~/.clawdbot/cron/jobs.json`
- Run history: `~/.clawdbot/cron/runs/<jobId>.jsonl`

**Schedule Types:**
- `at`: One-shot timestamp (ISO 8601)
- `every`: Fixed interval (ms)
- `cron`: 5-field cron expression with IANA timezone

**Execution Modes:**
1. **Main Session**: Enqueue system event, run on next heartbeat
2. **Isolated Session**: Dedicated agent turn in `cron:<jobId>`
   - Fresh session per run (no carry-over)
   - Summary posted to main session
   - Optional channel delivery

**Payload Example:**
```json
{
  "id": "morning-status",
  "schedule": { "kind": "cron", "expression": "0 7 * * *", "timezone": "America/Los_Angeles" },
  "sessionTarget": "isolated",
  "payload": {
    "kind": "agentTurn",
    "message": "Summarize inbox + calendar for today.",
    "model": "anthropic/claude-sonnet-4",
    "thinking": "high",
    "deliver": true,
    "channel": "whatsapp",
    "to": "+15551234567"
  },
  "deleteAfterRun": false
}
```

### Agentflow Current State

- No built-in scheduling
- External job schedulers required

### Recommendations for Agentflow

**High Priority:**

1. **Add Cron Job Tables**:
   ```sql
   CREATE TABLE agent_cron_jobs (
       id UUID PRIMARY KEY,
       agent_id UUID REFERENCES agents(id),
       tenant_id VARCHAR(100),
       name VARCHAR(255),
       schedule_type VARCHAR(20), -- 'at', 'every', 'cron'
       schedule_value TEXT,
       timezone VARCHAR(50),
       session_target VARCHAR(20), -- 'main', 'isolated'
       payload JSONB,
       enabled BOOLEAN DEFAULT true,
       delete_after_run BOOLEAN DEFAULT false,
       created_at TIMESTAMP,
       updated_at TIMESTAMP
   );

   CREATE TABLE agent_cron_runs (
       id UUID PRIMARY KEY,
       job_id UUID REFERENCES agent_cron_jobs(id),
       started_at TIMESTAMP,
       completed_at TIMESTAMP,
       status VARCHAR(20),
       result JSONB,
       error TEXT
   );
   ```

2. **Implement Cron Service**:
   - Background worker with APScheduler or similar
   - Support isolated sessions with fresh context
   - Run history with pruning

3. **Add Cron Endpoints**:
   ```python
   @router.post("/agents/{agent_id}/cron")
   async def create_cron_job(agent_id: str, job: CronJobCreate): ...
   
   @router.get("/agents/{agent_id}/cron/{job_id}/runs")
   async def get_job_runs(agent_id: str, job_id: str, limit: int = 50): ...
   ```

---

## 5. Skills Gating System

### Clawdbot Implementation

**Skill Definition (SKILL.md):**
```yaml
---
name: nano-banana-pro
description: Generate images via Gemini 3 Pro
metadata: {"clawdbot":{"requires":{"bins":["uv"],"env":["GEMINI_API_KEY"],"config":["browser.enabled"]},"primaryEnv":"GEMINI_API_KEY"}}
---
```

**Gating Types:**
- `requires.bins`: Binary must exist on PATH
- `requires.anyBins`: At least one binary must exist
- `requires.env`: Environment variable must be set
- `requires.config`: Config path must be truthy
- `os`: Platform restriction (`darwin`, `linux`, `win32`)
- `always: true`: Skip all gates

**Skill Precedence:**
1. Workspace skills (`<workspace>/skills/`)
2. Managed/local skills (`~/.clawdbot/skills`)
3. Bundled skills (from package)

**Per-Skill Configuration:**
```json
{
  "skills": {
    "entries": {
      "nano-banana-pro": {
        "enabled": true,
        "apiKey": "GEMINI_KEY_HERE",
        "env": { "GEMINI_API_KEY": "..." }
      }
    }
  }
}
```

### Agentflow Current State

- Database-backed tool registry
- No conditional gating
- Tools always available to configured agents

### Recommendations for Agentflow

**Medium Priority:**

1. **Add Tool Gating Configuration** to tool model:
   ```python
   class ToolGatingConfig(BaseModel):
       requires_env: List[str] = []
       requires_config: List[str] = []
       platforms: List[str] = []  # Empty = all platforms
       always_available: bool = False
   ```

2. **Implement Gating Check** at tool registration:
   ```python
   def is_tool_available(tool: Tool, context: ExecutionContext) -> bool:
       if tool.gating.always_available:
           return True
       for env_var in tool.gating.requires_env:
           if not os.getenv(env_var) and not get_config(env_var):
               return False
       return True
   ```

---

## 6. Agent-to-Agent Communication (Sessions Tools)

### Clawdbot Implementation

**Tool Set:**
- `sessions_list`: Discover active sessions with metadata
- `sessions_history`: Fetch transcript for a session  
- `sessions_send`: Message another session with reply-back loop
- `sessions_spawn`: Spawn isolated sub-agent run

**sessions_send Features:**
- Fire-and-forget (`timeoutSeconds = 0`) or wait for reply
- Reply-back ping-pong (up to 5 turns by default)
- `REPLY_SKIP` to stop ping-pong
- `ANNOUNCE_SKIP` to stay silent after completion
- Announce step delivers result to target channel

**sessions_spawn:**
- Creates `agent:<agentId>:subagent:<uuid>` session
- Non-blocking: Returns immediately with `{ runId, childSessionKey }`
- Auto-announces result to requester channel
- Sub-agents cannot spawn sub-agents (no recursion)

**Sandbox Visibility:**
- Sandboxed sessions only see sessions they spawned (configurable)

### Agentflow Current State

- Sub-agent service with delegation
- No cross-conversation communication
- No session discovery

### Recommendations for Agentflow

**Medium Priority:**

1. **Add Conversation Discovery Tool**:
   ```python
   @tool
   async def conversations_list(
       kinds: List[str] = None,  # 'active', 'agent', 'user'
       limit: int = 50
   ) -> List[ConversationSummary]:
       """List conversations this agent can access."""
   ```

2. **Add Cross-Conversation Messaging**:
   ```python
   @tool
   async def conversations_send(
       conversation_id: str,
       message: str,
       timeout_seconds: int = 30
   ) -> ConversationSendResult:
       """Send a message to another conversation."""
   ```

---

## 7. Multi-Channel Integration

### Clawdbot Implementation

**Supported Channels (14+):**
- WhatsApp (Baileys)
- Telegram (grammY)
- Discord (discord.js)
- Slack (Bolt)
- Google Chat
- Signal (signal-cli)
- iMessage / BlueBubbles
- Microsoft Teams
- Matrix, Mattermost, Zalo, etc.

**Channel Abstraction:**
- Each channel implements common interface
- Channels run simultaneously
- Per-channel configuration for allowlists, groups, media limits

**DM Pairing for Security:**
- Unknown senders receive pairing code
- `clawdbot pairing approve <channel> <code>` to whitelist
- `dmPolicy="open"` + `"*"` in allowlist for public access

**Session Routing:**
- DMs: Main session or per-peer isolation
- Groups: Isolated per group with mention gating
- Channel-specific chunking for message limits

### Agentflow Current State

- API-only access
- No direct messaging channel integrations

### Recommendations for Agentflow

**Medium Priority (Start with Slack/Discord):**

1. **Create Channel Abstraction Layer**:
   ```python
   class ChannelProvider(ABC):
       @abstractmethod
       async def send_message(self, target: str, content: str) -> None: ...
       
       @abstractmethod
       async def receive_messages(self) -> AsyncGenerator[IncomingMessage, None]: ...
       
       @abstractmethod
       def format_message(self, content: str, context: ChannelContext) -> str: ...
   ```

2. **Add Slack Integration** (most enterprise value):
   - Bolt SDK
   - Workspace app with slash commands
   - DM and channel support

---

## 8. Docker Sandboxing

### Clawdbot Implementation

**Sandbox Modes:**
- `off`: No sandboxing (tools run on host)
- `non-main`: Sandbox only non-main sessions (groups/channels)
- `all`: Every session runs in sandbox

**Sandbox Scope:**
- `session`: One container per session
- `agent`: One container per agent
- `shared`: Single container for all sandboxed sessions

**Workspace Access:**
- `none`: Tools see sandbox workspace only
- `ro`: Agent workspace mounted read-only
- `rw`: Agent workspace mounted read/write

**Configuration:**
```json
{
  "agents": {
    "defaults": {
      "sandbox": {
        "mode": "non-main",
        "scope": "session",
        "workspaceAccess": "none",
        "docker": {
          "image": "clawdbot-sandbox:bookworm-slim",
          "network": "none",
          "binds": ["/source:/source:ro"],
          "setupCommand": "apt-get update && apt-get install -y python3"
        }
      }
    }
  }
}
```

**Tool Policy Layers:**
1. Tool allow/deny policy (global/per-agent)
2. Sandbox tool restrictions
3. Elevated escape hatch (runs on host)

### Agentflow Current State

- Multi-tenant isolation at database level
- Approval workflows for tool execution
- No per-session sandboxing

### Recommendations for Agentflow

**Lower Priority (depends on use case):**

1. **Add Optional Sandbox Mode** for specific agents:
   ```python
   class AgentSandboxConfig(BaseModel):
       enabled: bool = False
       image: str = "agentflow-sandbox:latest"
       network: str = "none"
       workspace_access: Literal["none", "ro", "rw"] = "none"
   ```

2. **Implement Container Pool** for sandbox execution

---

## Implementation Priority Summary

### Immediate (High Impact, Moderate Effort)

1. **Model Failover Chains** - Add fallback configuration and cooldown tracking
2. **Tool Result Pruning** - Implement selective pruning of old tool results
3. **Cron/Scheduling** - Built-in task scheduling for agents

### Short-Term (Medium Impact)

4. **WebSocket for Real-Time** - Presence and typing indicators
5. **Skills Gating** - Conditional tool availability
6. **Agent-to-Agent Tools** - Cross-conversation communication

### Medium-Term (Strategic)

7. **Slack/Discord Integration** - Multi-channel messaging
8. **Docker Sandboxing** - Per-session isolation option

---

## References

- Clawdbot Documentation: https://docs.clawd.bot
- Clawdbot GitHub: https://github.com/clawdbot/clawdbot
- Gateway Protocol: https://docs.clawd.bot/gateway/protocol
- Model Failover: https://docs.clawd.bot/concepts/model-failover
- Session Pruning: https://docs.clawd.bot/concepts/session-pruning
- Cron Jobs: https://docs.clawd.bot/automation/cron-jobs
- Skills: https://docs.clawd.bot/tools/skills
- Session Tools: https://docs.clawd.bot/concepts/session-tool
- Sandboxing: https://docs.clawd.bot/gateway/sandboxing
