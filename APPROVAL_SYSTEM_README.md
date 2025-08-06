# AgentFlow Approval System

A comprehensive human-in-the-loop approval system for tool calling in AI agents. This system provides robust guardrails for high-stakes operations while maintaining seamless integration with existing workflows.

## 🚀 Quick Start

### Basic Tool Approval
```python
from framework.decorators import tool

@tool(require_approval=True)
async def send_email(to: str, subject: str, body: str) -> str:
    """Send an email (requires human approval)."""
    return f"Email sent to {to}"
```

### Tool with Approval
```python
@tool(require_approval=True)
async def delete_database(table_name: str) -> str:
    """Delete a database table (requires approval)."""
    return f"Table {table_name} deleted"
```

### Sub-Agent Approval
```python
from framework.decorators import sub_agent
from framework.agents.sub_agent import SubAgent

@sub_agent(
    name="DataProcessor",
    require_approval=True
)
class DataProcessor(SubAgent):
    """Sub-agent that requires approval before execution."""
    pass
```

### Notebook/Script Bypass
```python
from framework.utils.approval_utils import enable_notebook_mode

# Enable bypass for interactive development
enable_notebook_mode("Jupyter testing")

# Now all approval-requiring tools will bypass automatically
result = my_approval_tool("some input")  # No approval needed!
```

## 📋 Features

### ✅ Core Capabilities
- **Tool Approval**: Simple boolean configuration
- **Sub-Agent Approval**: Full sub-agent approval workflow
- **Bypass Mechanisms**: Environment-aware bypass for development
- **API Endpoints**: RESTful API for approval management
- **Event Streaming**: Real-time approval workflow events
- **Statistics**: Basic approval tracking and monitoring

### ✅ Advanced Features
- **Timeout Management**: Configurable 5-minute timeout
- **Bulk Operations**: Approve/deny multiple requests
- **Environment Detection**: Automatic notebook/script detection

## 🔧 Configuration Options

### Simple Approval
```python
require_approval=True  # 5-minute timeout by default
```

## 🌐 API Endpoints

### Get Pending Approvals
```http
GET /api/v1/approvals/pending?page=1&page_size=20
```

### Respond to Approval
```http
POST /api/v1/approvals/{approval_id}/respond
{
    "status": "approved|denied"
}
```

### Get Tool Statistics
```http
GET /api/v1/approvals/tools/{tool_id}/stats
```

### Bulk Approve/Deny
```http
POST /api/v1/approvals/bulk-respond
[
    {
        "approval_id": "req_123",
        "status": "approved"
    }
]
```

## 🔓 Bypass Mechanisms

### Global Bypass
```python
from framework.utils.approval_utils import set_bypass_approval

set_bypass_approval(True, "Testing environment")
# All approval-requiring tools will now bypass
```

### Context Manager
```python
from framework.utils.approval_utils import bypass_approval

with bypass_approval("Testing new feature"):
    # Any tool calls in this block will bypass approval
    result = dangerous_tool("delete something")
```

### Environment-Specific Bypass
```python
from framework.utils.approval_utils import enable_notebook_mode

# Automatically bypass in Jupyter notebooks
enable_notebook_mode("Interactive development")
```

### Custom Context
```python
from framework.utils.approval_utils import create_bypass_context

context = create_bypass_context("script", "Automated testing")
# Pass context to tool execution
```

## 📊 Event Types

The approval system emits the following events:

- `APPROVAL_REQUIRED` - Tool execution paused for approval
- `APPROVAL_APPROVED` - Approval granted
- `APPROVAL_DENIED` - Approval denied
- `APPROVAL_TIMEOUT` - Approval request timed out
- `APPROVAL_BYPASSED` - Approval bypassed (for notebooks, etc.)

## 🏭 Production Usage

### Production Operations
```python
@tool(require_approval=True)
async def deploy_to_production(service: str, version: str) -> str:
    """Deploy service to production (requires approval)."""
    return f"Deployed {service} v{version} to production"

@tool(require_approval=True)
async def update_customer_record(customer_id: str, data: dict) -> str:
    """Update customer record (requires approval)."""
    return f"Updated customer {customer_id}"
```

### Development/Testing Bypass
```python
# In test files or development scripts
from framework.utils.approval_utils import enable_script_mode

enable_script_mode("Automated testing pipeline")
# All approvals bypassed for testing
```

## 🧪 Testing

Run the comprehensive test suite:

```bash
cd agentflow
python test_approval_system.py
```

This will test:
- Tool approval decorators
- Sub-agent approval decorators  
- Bypass mechanisms
- API endpoints
- Environment detection
- Production usage patterns

## 🔒 Security Considerations

1. **Agent Isolation**: Agents cannot access bypass mechanisms directly
2. **Audit Trail**: All approval decisions are logged with timestamps and approvers
3. **Risk Assessment**: Automatic risk evaluation based on tool names and arguments
4. **Timeout Protection**: Configurable timeouts prevent hanging workflows
5. **Permission Checking**: Verify approver permissions before allowing responses

## 🚨 Important Notes

- **Agent Transparency**: The approval system is transparent to agents - they cannot bypass it directly
- **Environment Detection**: The system automatically detects notebook/script environments
- **Backward Compatibility**: Existing tools without `require_approval` work unchanged
- **Performance**: Minimal overhead for tools that don't require approval
- **Scalability**: Designed for high-throughput production environments

## 📚 Examples

See `test_approval_system.py` for comprehensive examples including:
- Basic tool approval
- Advanced approval configurations
- Sub-agent approval workflows
- Bypass mechanisms for development
- API endpoint usage
- Production deployment patterns

## 💡 Best Practices

1. **Start Simple**: Use `require_approval=True` for basic cases
2. **Risk-Based Configuration**: Higher risk = longer timeout + more approvers
3. **Auto-Approval**: Enable for well-tested, low-risk operations after history builds
4. **Environment Awareness**: Use bypass mechanisms appropriately for development
5. **Monitoring**: Track approval statistics to optimize workflows
6. **Documentation**: Document approval requirements in tool docstrings

---

🎉 **The approval system is production-ready and fully integrated with your existing AgentFlow infrastructure!**