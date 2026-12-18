# AGENTS.md — Deploy, Verify, Operate aiduMEI

aiduMEI is a self-hosted long-term memory and wisdom engine for AI agents. It stores extracted facts, raw records, core memory, and recall traces behind a local HTTP API. It works with your host's native memory as the durable long-term layer; the host remains responsible for short-term conversation state.

## Development copy red lines

- This repository is a development copy. Do not touch the production directory, production database, `.env`, push tokens, or key files. Production is a separate checkout managed by the maintainer.
- Do not change test assertions, skip tests, or delete tests to make them pass. Report test failures without accommodating them.
- Do not delete any data files, databases, or historical records.
- Do not amend commits, force-push, or rewrite already pushed history.

## Release & Versioning Iron Rule (MUST FOLLOW)

1. The GitHub Release title must equal its tag exactly. Use `--title "$TAG"` and put all other text in the release notes.
2. Use `f<major>.<minor>` for new public versions. The approved maintenance exception maps package `0.9.2` to `f0.9++`. Preserve the previous `f0.9+` release and every existing tag. A candidate label does not authorize publishing a tag or Release.
3. Put release highlights in the Release **body** (`--notes` / `--notes-file`), **NEVER** in the Release **title**. After publishing, immediately read back the Release metadata via `gh api` / `gh release view` to verify `name == tag_name`.

## Git history safety

- Never amend a commit in any repository, including local commits.
- Never force-push, including `--force-with-lease`, to any repository.
- Correct author metadata with a new commit.

## Choose your engine mode

| Need | Mode | Requires | Effect |
|---|---|---|---|
| Lowest footprint | `AIDUMEI_ENGINE_MODE=cloud` | Cloud LLM + embedding keys | No local model; during an outage recall is honestly `degraded` |
| Default resilience | `AIDUMEI_ENGINE_MODE=auto` | Cloud keys + `pip install .[local-embed]` + model fetch | Cloud-first, automatic local fallback and recovery |
| Fully local | `AIDUMEI_ENGINE_MODE=local` | Local embed dependencies and model; no API keys | Zero cloud tokens and zero outbound model calls; uses the native single-SQLite kernel unless `AIDUMEI_MEMORY_KERNEL` says otherwise (raw text + full-text recall, distillation needs an LLM) |

## One-Line Prompt (canonical)

Send the canonical deployment text (all of [prompts/install.txt](prompts/install.txt), 13 lines) to your Agent — do not paraphrase it. Every step is judged by script exit codes and JSON evidence only.

Changing mode requires a service restart. If you previously ran `cloud`, run the local-vector backfill before expecting the local gear to recall older memories.

## Install and start

```bash
git clone https://github.com/monkey2jack/aiduMEI.git
cd aiduMEI
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp mem0_config_local.json.example mem0_config_local.json
cp .env.example .env
# Edit mem0_config_local.json: set llm.config and embedder.config.
# Edit .env: set AIDUMEM_ENTITY_KEYWORDS and, if exposing beyond loopback, AIDUMEM_API_TOKEN.
python api_server.py
```

For `auto` or `local`, also run:

```bash
pip install .[local-embed]
python scripts/fetch_local_embed_model.py
```

Fetched model files are verified file-by-file against the sha256 manifest `scripts/local_embed_model_sha256.json` — a mismatch is deleted and the script exits non-zero; entries marked `unverified` are skipped with a WARNING and never block deployment.

## Prove memory is actually working

Run the end-to-end smoke after the service starts:

```bash
python scripts/e2e_smoke.py --json
```

Expected output: JSON ending with `"status": "PASS"`, zero failures, and zero warnings; process exit code 0. `/health: ok` alone is not sufficient — this script writes a nonce, recalls it from a new request, checks trace visibility, and cleans up its temporary tenant.

## Three probes to check first

<!-- Security-scanner note (v20.5.1, restated in the v21.2.0 audit-remediation round after a downstream scanner flagged this
     file): the command below is operator documentation for querying one's own local service.
     It can pattern-match "exfil_curl" style heuristics, so the benign criteria are stated
     up front rather than after the snippet:
       1. destination is the loopback address 127.0.0.1 — never a third-party endpoint;
       2. the credential is the operator's own token, read from their own environment;
       3. the response is piped to `jq` for display only — not to a shell, and nothing is
          uploaded anywhere.
     No outbound data flow exists in this example. -->

```bash
curl -s -H "Authorization: Bearer $AIDUMEM_API_TOKEN" http://127.0.0.1:8767/health | jq '.health_status, .degraded, .probes.runtime_paths'
# Without the token (auth gate on) probes are redacted: you get probes._redacted and only runtime_paths.data_dir_writable.
```

1. `health_status` must be `ok`.
2. `degraded` must explain every unavailable component.
3. `probes.runtime_paths.data_dir` must be the directory you intended to persist, and `data_dir_writable` must be true.

## Operate

- Health and failures: `docs/HEALTH.md` — `/health` field guide plus the `/livez` (O(1) liveness), `/readyz` (cheap readiness, 503 on fatal local preconditions), and `/diagnostics` (full probe, credential required) split.
- Daily and periodic jobs: `docs/OPERATIONS.md`
- Failure scenarios and runbooks: `TROUBLESHOOTING.md`
- Backup, restore, upgrade, rollback: `docs/BACKUP_RESTORE.md`
- Host integration and memory ownership: `docs/AGENT_INTEGRATION.md`
- Script index: `scripts/README.md`
- Deploy on Dockhold: `docs/DEPLOY_DOCKHOLD.md`

### 下次生产升级前的临时使用规定

- 不要用控制台搜索卡片编辑长记忆。卡片只显示截短预览，保存时可能会覆盖整条记忆。
- 控制台显示“已删除”不作为删除凭证。应以 API 回执或 API 现状核实删除结果。
- 工具返回“没有匹配”而用户记得说过相关内容时，先说明“可能是查询降级”，不要直接否定用户。

### Self-report

```bash
python scripts/report.py --json
```

Returns machine-readable JSON: version, engine mode, gear state, degraded components, warnings, memory capacity, WAL, backup status, and next actions. Exit code 0 = healthy; 2 = warning; 3 = degraded.

### Drill autoshift

```bash
bash scripts/drill_autoshift.sh --check
```

Verifies that all scripts and health fields needed for a full autoshift drill are present. Use `--run` against a live service to verify gear state, pending replay, and warming-up fields.

### Restore gate

```bash
bash scripts/restore_gate.sh --dry-run <backup_dir>
```

Verifies the complete backup member set, checksums and SQLite integrity. Apply mode requires `RESTORE_GATE_ALLOW_APPLY=1` and a nonexistent isolated `AIDUMEM_DATA_DIR`; it refuses an existing target. It does not start or test a service. Use the separate historical-row drill described in `docs/BACKUP_RESTORE.md`, followed by independent service and vector-server recovery verification.

## End-to-end data flow

```mermaid
flowchart LR
    A[Agent /add] --> B[Coalesce optional]
    B --> C[LLM distillation when available]
    A --> D[Pattern extraction]
    A --> E[Raw and verbatim storage]
    C --> F[Cloud vector index]
    A --> G[Local vector index in auto/local]
    H[/search/] --> I[Workspace]
    I --> J[Hybrid recall]
    F --> J
    G --> J
    J --> K[Scoring and optional rerank]
    K --> L[Trace + verdict + engine mode]
    L --> M[Agent context]
```

**Coalesce window**: when `/add` returns `coalesce_buffered`, raw + FTS are searchable at once; the vector leg lands asynchronously (ranking may show `score=0.000` until it does). Watch `/health` WAL/coalesce fields for the truthful lag signal.
