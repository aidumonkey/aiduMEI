# aiduMEI Hermes plugin

**aiduMEI - Memory Engine Insight ｜ 爱嘟优忆思 ｜ 不止于美 ｜ a general-purpose wisdom engine for AI agents**

🌐 [中文](README.md)

This plugin connects Hermes to aiduMEI through the Hermes `MemoryProvider` interface, providing recall, ingestion and built-in memory spill/compaction for a session.

## Install

Copy this directory into the Hermes plugin directory:

```bash
mkdir -p "$HERMES_HOME/plugins/aidumei"
cp integrations/hermes/__init__.py integrations/hermes/plugin.yaml "$HERMES_HOME/plugins/aidumei/"
```

## Configure

Under `memory.aidumei` in `$HERMES_HOME/config.yaml`:

```yaml
memory:
  aidumei:
    base_url: http://127.0.0.1:8767
    key_file: ~/.aidumei/agent.key
    user_id: default
    bank_id: default
    spill_ratio: 0.8
```

The plugin reads the local agent key from `key_file`. `base_url`, `key_file`, `user_id`, `bank_id` and `spill_ratio` can all be adjusted per deployment.

## Requirements

Hermes must be installed and must provide `MemoryProvider`, `RecallStatus` and `spawn_context_thread` from `agent.memory_provider`.

## CI

GitHub Actions is disabled and retained only as historical configuration. GitLab CI is the source of truth for new checks and merge gating.

## Note

This directory is aiduMEI's own Hermes adapter (it reads a local `key_file`). The SDK edition intended for the official Hermes plugin catalogue — `hermes_sdk` entry point plus profile-scoped secret access — will be adapted separately once the upstream secret-reader API lands; it is not part of this version.
