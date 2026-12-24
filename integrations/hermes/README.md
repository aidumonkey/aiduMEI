# aiduMEI Hermes 插件

**aiduMEI — Memory Engine Insight ｜ 爱嘟优忆思 ｜ 不止于美 ｜ 通用智能体智慧引擎**

🌐 [English](README_EN.md)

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

## 说明

本目录是 aiduMEI 自用的 Hermes 适配器（读取本机 `key_file`）。面向 Hermes 官方插件目录上架的 SDK 版本（`hermes_sdk` 入口 + profile-scoped 密钥读取）在官方密钥接口就绪后单独适配，不在此版本内。
