# Settings

The `Settings` class manages user preferences and platform configuration.

## Retrieving settings

```python
import agentflow as af

settings = await af.Settings.get()

print(settings)
# {"default_agent": "MainAgent", "timezone": "America/New_York", ...}
```

## Updating settings

```python
await af.Settings.update({
    "default_agent": "RecordsAgent",
    "timezone": "America/Chicago",
    "language": "en",
})
```

## Resetting to defaults

```python
await af.Settings.reset()
```

## Viewing defaults

```python
defaults = await af.Settings.get_defaults()
print(defaults)
```

---

# Memory

The `Memory` class provides access to persistent memory blocks — structured data the agent retains across conversations to personalize responses.

## Listing memory blocks

```python
blocks = await af.Memory.list_blocks()

for block in blocks:
    print(f"{block.block_type}: {block.content[:80]}...")
```

## Retrieving a block

```python
block = await af.Memory.get_block("core")
print(block.content)
# "Prefers concise answers. Uses metric units. Timezone: PST."
```

## Updating a block

```python
await af.Memory.update_block(
    "core",
    {"content": "Prefers concise answers. Uses metric units. Timezone: EST."},
)
```

## Deleting a block

```python
await af.Memory.delete_block("core")
```