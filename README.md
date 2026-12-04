> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 临床受试方案对话检索（`clinical_trial_rag`）

面向医院临床试验协调员（CRC）的多轮入排标准对话检索与权限-版本失效后端引擎，完全基于 Python 3.11 标准库构建，零第三方依赖。

## 核心能力

- **前置盲态权限隔离**：按研究中心、方案编号、角色密级（`PUBLIC_PROTOCOL` / `SITE_BLINDED` / `UNBLINDED_PHARMACY` / `DSMB_RESTRICTED`）在检索打分前过滤条款，双向核验方案-中心授权一致性并通过版本号乐观锁阻断陈旧提交。
- **伦理修订版本截断与时区归一**：统一归一化 `Z` 与 `+08:00` 混用时间戳至 UTC 时间桶，严格按 `as_of` 时刻截断未生效未来草案，避免未来版本条款与 IDF 统计量穿越。
- **多轮追问指代消解与字符级对齐**：追踪前序化验指标、医学条件与方案编号，对中英混排、全角符号、组合字符与医学单位保留原文精确 `[start, end)` 字符偏移。
- **引用作废、校准拒识与审计台账**：方案伦理升版、中心授权撤销或配置哈希变化时即时作废旧会话引用并触发重检；经温度缩放置信度校准与 OOD/越权解盲拒识门限后，写入带哈希链的 SQLite WAL 问答台账并支持原子 JSON 导出。
- **分中心伦理备案裁定（M8）**：总中心修订与分中心本地备案分离——备案记录绑定修订正文指纹，登记重试幂等、异正文冲突 409 且绝不覆盖已生效正文；总中心新版已生效而本中心尚未备案时，按追问涉及的**条件级变更**裁定：命中变更的入排/排除条件（含新版新增排除）返回 `SITE_FILING_PENDING_CHANGED_CONDITION` 暂缓，未受影响的问法继续按本中心已备案旧版检索；备案被暂停/撤回时作废修订立即退出召回、旧引文以 `SITE_FILING_SUSPENDED/WITHDRAWN` 同时失效并回落上一有效备案。每次问答回执（含台账记录）写明采用的修订、备案号与裁定依据。

## 快速开始（Python 3.11 标准库）

```bash
# 1. 运行全套单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 回放正常多轮入排追问并导出原子 JSON 台账
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data replay-sample --sample-dir ./sample_data --export-json ./data/ledger_normal.json

# 3. 运行脏数据审计套件（孤立引用、乐观锁冲突、未来版本探测、越权盲底、OOD 拒识）
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data audit-dirty --sample-dir ./sample_data --export-json ./data/ledger_dirty.json

# 4. 启动 HTTP 服务（默认 127.0.0.1:8000；Compose 映射宿主机 18338:8000）
PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data serve --host 127.0.0.1 --port 8000
```

### 分中心伦理备案裁定示例（样本数据已内置 `sample_data/site_ethics_filings.json`）

样本中 `ONCO-2026-III` 总中心 `AMD-3.0` 已于 2026-11-15 生效，而 `SITE-GZ-03`、`SITE-SH-02` 仅完成 `AMD-2.0` 备案；`SITE-BJ-01` 已完成 `AMD-3.0` 备案。以 2026-12-04 广州中心为例：

```bash
# 追问涉及 AMD-2.0→AMD-3.0 变更的 eGFR 阈值（60→50 mL/min）→ 暂缓，不引用旧版正文作答
curl -s -X POST http://127.0.0.1:8000/api/v1/ask -H 'Content-Type: application/json' -d '{
  "session_id": "SES-GZ-DEMO-1", "protocol_id": "ONCO-2026-III", "site_id": "SITE-GZ-03",
  "user_id": "pi_chen_04", "asked_at": "2026-12-04T10:00:00+08:00",
  "query": "筛选期 eGFR 肌酐清除率阈值是多少？"}'
# -> brief.decision_code = SITE_FILING_PENDING_CHANGED_CONDITION；
#    site_filing.adopted_amendment_id = AMD-2.0，central_active_amendment_id = AMD-3.0，
#    site_filing.impact.touched_clause_ids = ["INC-02"]，回执 filing_attribution 写明依据。

# 追问不涉及变更条件（ECOG 0–1 分、预期生存期 ≥12 周两版一致）→ 沿用 GZ 已备案 AMD-2.0 正常检索
curl -s -X POST http://127.0.0.1:8000/api/v1/ask -H 'Content-Type: application/json' -d '{
  "session_id": "SES-GZ-DEMO-2", "protocol_id": "ONCO-2026-III", "site_id": "SITE-GZ-03",
  "user_id": "pi_chen_04", "asked_at": "2026-12-04T10:05:00+08:00",
  "query": "ECOG PS 体能评分和预期生存期要求是什么？"}'
# -> GROUNDED_BRIEF_READY，引文全部来自 AMD-2.0，answer_summary 首行写明备案号 GZ-EC-FIL-20261102-01。

# 广州完成 AMD-3.0 备案后，同一 eGFR 问法即采用新版（也可用 CLI）
curl -s -X POST http://127.0.0.1:8000/api/v1/site-filings -H 'Content-Type: application/json' -d '{
  "protocol_id": "ONCO-2026-III", "site_id": "SITE-GZ-03", "amendment_id": "AMD-3.0",
  "filing_no": "GZ-EC-FIL-20261204-03", "filed_at": "2026-12-04T00:00:00Z"}'

# 暂停北京中心 AMD-3.0 备案（expected_version 取 GET /api/v1/site-filings 的当前 version）
curl -s -X POST http://127.0.0.1:8000/api/v1/site-filings/update -H 'Content-Type: application/json' -d '{
  "filing_id": "<FILING_ID>", "expected_version": 1, "status": "SUSPENDED",
  "updated_at": "2026-12-04T10:00:00+08:00", "reason": "伦理办暂停"}'
# 之后同会话再问：AMD-3.0 立即退出召回，旧引文 expiry_reason=SITE_FILING_SUSPENDED，回落 AMD-2.0。
```

CLI 等价管理入口：`PYTHONPATH=src python3 -m clinical_trial_rag --data-dir ./data site-filings list|file|update|resolve ...`。

## HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康状态、配置哈希、DAG 拓扑与台账完整性 |
| `GET` | `/routes` | 返回已注册接口清单 |
| `GET` | `/api/v1/grants` | 查询研究中心与盲态角色授权记录 |
| `POST` | `/api/v1/grants/update` | 带乐观锁版本号的授权更新/撤销（陈旧版本返回 409） |
| `GET` | `/api/v1/protocols` | 查询伦理修订历史与指定时刻生效快照 |
| `POST` | `/api/v1/amendments` | 录入伦理修订方案及条款（同载荷重试幂等返回 200；异正文同 ID 返回 409，已生效正文不可覆盖） |
| `GET` | `/api/v1/site-filings` | 查询分中心伦理备案记录（可按 `protocol_id`/`site_id`/`status` 过滤；兼容别名 `/api/v1/site-ethics-filings`、`/api/v1/ethics-filings`、`/api/v1/filings`） |
| `POST` | `/api/v1/site-filings` | 登记分中心伦理备案（绑定修订指纹；重复同载荷返回 200 `idempotent_replay=true`） |
| `POST` | `/api/v1/site-filings/update` | 带乐观锁版本号的备案暂停/撤回/恢复（陈旧版本返回 409 `STALE_FILING_VERSION`） |
| `POST` | `/api/v1/site-filings/resolve` | 不写台账的站点适用版本与条件级变更裁定试算（供前端/核验） |
| `POST` | `/api/v1/ask` | 执行多轮盲态受限入排检索并落盘问答回执（响应含 `site_filing` 采用修订与依据，回执含 `filing_attribution`） |
| `GET` | `/api/v1/audit/integrity` | 双向授权引用一致性与台账哈希链核验 |
| `GET` | `/api/v1/ledger` | 查询问答审计台账（支持会话/方案/拒识过滤） |

## 容器构建

`Dockerfile` 基于 `python:3.11-slim`，不执行联网装包。通过 `compose.yaml` 映射宿主机 `18338` 端口至容器 `8000` 端口。
