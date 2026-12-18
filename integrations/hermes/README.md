# aiduMEI Hermes 插件

此插件通过 Hermes 的 `MemoryProvider` 接口连接 aiduMEI，为会话提供记忆召回、写入和内置记忆水位线整理功能。

## 安装

将本目录复制到 Hermes 插件目录：

```bash
mkdir -p "$HERMES_HOME/plugins/aidumei"
cp integrations/hermes/__init__.py integrations/hermes/plugin.yaml "$HERMES_HOME/plugins/aidumei/"
```

## 配置

在 `$HERMES_HOME/config.yaml` 的 `memory.aidumei` 下配置：

```yaml
memory:
  aidumei:
    base_url: http://127.0.0.1:8767
    key_file: ~/.aidumei/agent.key
    user_id: default
    bank_id: default
    spill_ratio: 0.8
```

插件通过 `key_file` 读取本机 agent key。`base_url`、`key_file`、`user_id`、`bank_id` 和 `spill_ratio` 均可按部署环境调整。

## 依赖

需要安装 Hermes，并由 Hermes 提供 `agent.memory_provider` 模块中的 `MemoryProvider` 接口、`RecallStatus` 和 `spawn_context_thread`。
