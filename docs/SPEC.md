# 临床受试方案对话检索契约与数据规范

## 1. 模块依赖拓扑（严格 DAG）

- Layer 0（无跨模块依赖）：`blinded_role_guard`、`protocol_amend_vault`、`dialog_coref_tracker`、`site_ethics_filing`（仅只读依赖 `protocol_amend_vault` 的修订/差异门面）
- Layer 1：`eligibility_retriever` -> 仅通过公开门面依赖 Layer 0 三个子包
- Layer 2：`citation_expiry_check` -> 仅通过公开门面依赖 `blinded_role_guard`、`protocol_amend_vault`、`site_ethics_filing`（站点裁定结果以数据对象注入）、`eligibility_retriever`
- Layer 3：`evidence_brief_builder` -> 仅通过公开门面依赖 `eligibility_retriever`、`citation_expiry_check`
- Layer 4：`crc_query_ledger` -> 仅通过公开门面依赖 `evidence_brief_builder`、`citation_expiry_check`
- 编排层：`pipeline.py`、`cli.py`、`server.py` 串联 M1..M8，不引入跨模块反向依赖。

### 1.1 分中心伦理备案（M8）版本裁定规则

- 总中心修订按 `effective_epoch <= as_of` 时间截断得到中央现行版 `C`；分中心备案表按
  `(protocol_id, site_id, amendment_id)` 唯一，备案通过 `revision_digest` 与不可变修订正文绑定。
- 站点在该方案下**无任何备案记录**时，保持既有行为：直接采用中央时间截断快照（`CENTRAL_DEFAULT_NO_SITE_FILING`）。
- 中央现行版 `C` 在该站点存在 `FILED` 且 `filed_epoch <= as_of` 的备案 → 采用 `C`（`SITE_FILED_CURRENT`），回执写明备案号、备案时间与修订指纹。
- 中央现行版 `C` 尚未备案（无有效 `FILED` 记录）时，取站点最近一个仍有效备案旧版 `L`：
  - 对 `L→C` 做**条件级**差异分析（阈值变更 / 新增条件 / 删除条件 / 语义改写），并按追问（含指代消解后的改写文本）命中的筛选条件裁定：
    - 追问涉及变更的入排/排除条件 → `SITE_LEGACY_FILED_CHANGED_CONDITION_DEFER`，决策码 `SITE_FILING_PENDING_CHANGED_CONDITION`，暂缓作答且不输出旧版引证；
    - 追问不涉及任何变更条件 → `SITE_LEGACY_FILED_UNAFFECTED`，照常基于 `L` 检索作答，摘要与回执注明沿用旧版及备案依据。
  - 仅程序性条款（药房配药、盲态/揭盲）或取值未变的措辞改写不触发暂缓。
- 中央现行版备案在 `as_of` 时刻已 `SUSPENDED`/`WITHDRAWN` → 该修订立即退出召回，回落最近有效备案旧版（`SITE_FILING_VOID_FALLBACK`），旧引文以 `SITE_FILING_SUSPENDED`/`SITE_FILING_WITHDRAWN` 原因失效；无回落版本 → `SITE_NO_USABLE_FILING`（决策码 `SITE_NO_EFFECTIVE_SITE_FILING`）。
- 备案状态指纹 `filing_digest` 进入缓存键；备案状态/版本变化即绕过旧缓存。所有裁定结果（模式、采用修订、备案号、依据、条件差异）随问答回执哈希链封存。

## 2. 盲态访问密级模型

| 密级标识 | 允许角色示例 | 适用条款范围 |
|---|---|---|
| `PUBLIC_PROTOCOL` | 全部已授权中心成员 | 公开方案入排原则、年龄及体能评分 |
| `SITE_BLINDED` | `BLINDED_CRC`、`BLINDED_PI` | 中心盲态化验指标阈值与洗脱窗口细节 |
| `UNBLINDED_PHARMACY` | `UNBLINDED_PHARMACIST` | 非盲药房配药剂量、安慰剂外观与 IWRS 编号规程 |
| `DSMB_RESTRICTED` | `DSMB_STATISTICIAN` | 期中分析揭盲规则与安全委员会触发条件 |

## 3. SQLite WAL 核心表字典

- `protocol_registry(protocol_id PK, study_title, sponsor_code, updated_at)`：试验方案注册元数据。
- `protocol_site_links(protocol_id, site_id, PK)`：方案声明授权的研究中心集合。
- `site_role_grants(grant_id PK, site_id, protocol_id, user_id, role_name, allowed_tiers_json, status, version, updated_at)`：用户中心角色授权，由 `version` 乐观锁保护。
- `acl_audit_events(event_id PK, grant_id, action, old_version, new_version, created_at, detail_json)`：授权变更流水。
- `protocol_amendments(protocol_id, amendment_id, PK, ethics_approval_no, effective_at_utc, effective_epoch, supersedes, summary, revision_digest)`：伦理修订头表，按 `effective_epoch` 索引。
- `protocol_clauses(protocol_id, amendment_id, clause_id, PK, section, blinded_tier, site_scope_json, title, text, text_sha256)`：修订条款表。修订正文一经入库即不可变：同主键同指纹的重试为幂等 no-op，同主键异正文返回 `AmendmentBodyConflictError`（HTTP 409 `AMENDMENT_BODY_IMMUTABLE`），绝不覆盖。
- `site_ethics_filings(filing_id PK, protocol_id, site_id, amendment_id, UNIQUE(protocol_id,site_id,amendment_id), filing_no, status, revision_digest, filed_at_utc, filed_epoch, version, status_changed_at_utc, status_changed_epoch, reason, note, updated_at_utc)`：分中心伦理备案表，`status ∈ {FILED, SUSPENDED, WITHDRAWN}`，由 `version` 乐观锁保护（失配抛 `StaleFilingVersionError`，HTTP 409 `STALE_FILING_VERSION`）。
- `site_filing_audit_events(event_id PK AUTOINCREMENT, filing_id, action, old_status, new_status, old_version, new_version, created_at_utc, detail_json)`：备案登记/暂停/撤回/恢复流水。
- `crc_query_receipts(seq_id PK, receipt_id UNIQUE, session_id, turn_no, ..., revision_digest, acl_digest, config_hash, code_version, cache_key, decision_code, prev_receipt_sha256, receipt_sha256, recorded_at_utc, filing_attribution_json)`：哈希链问答台账表；`filing_attribution_json` 封存本次采用的分中心修订、备案号与裁定依据（旧库自动 `ALTER TABLE` 补列，历史行原样保留）。

## 4. 关键状态码契约

- `GROUNDED_BRIEF_READY`：通过权限过滤、修订校验、OOD 门限与温度校准阈值，输出带逐条原文引证的摘要。
- `REFUSED_BLINDED_PRIVILEGE_PROBE`：检测到盲态角色试探盲底/随机表/揭盲信息，强制拦截。
- `REFUSED_OOD_QUERY`：查询与现行授权条款语义分布偏离（能量或重叠度触发门限），显式拒识。
- `REFUSED_LOW_CALIBRATED_CONFIDENCE`：温度缩放后置信度低于配置阈值，要求补充具体指标。
- `ALL_CANDIDATES_BLINDED_DENIED`：当前账号对生效版本条款全部无权访问。
- `EMPTY_HIT_NO_AUTHORIZED_CLAUSE`：授权条款非空但未检索到超过得分下限的条款。
- `NO_EFFECTIVE_PROTOCOL_AMENDMENT`：所查 `as_of` 时刻尚无生效伦理修订。
- `SITE_FILING_PENDING_CHANGED_CONDITION`：总中心新版已生效但本中心尚未备案，且追问涉及新旧版间发生变化的入排/排除筛选条件；旧版可能遗漏新增/收紧条件，裁定暂缓（不输出引证）。
- `SITE_NO_EFFECTIVE_SITE_FILING`：本中心在 `as_of` 时刻没有任何有效备案版本（未备案且无旧版可沿用，或唯一备案已暂停/撤回且无回落版本）。

备案作废对应的引文失效原因（写入 `CitationExpiryReport.expired_citations[].expiry_reason`）：

- `SITE_FILING_SUSPENDED` / `SITE_FILING_WITHDRAWN`：pin 引用的修订在该站点的备案于提问时刻前被暂停/撤回，修订立即退出召回。
- 站点裁定模式 `basis_code`：`CENTRAL_DEFAULT_NO_SITE_FILING`、`SITE_FILED_CURRENT`、`SITE_LEGACY_FILED_UNAFFECTED`、`SITE_LEGACY_FILED_CHANGED_CONDITION_DEFER`、`SITE_FILING_VOID_FALLBACK`、`SITE_NO_USABLE_FILING`、`NO_CENTRAL_EFFECTIVE_AMENDMENT`。

## 5. 缓存失效与原子导出

- 缓存键由 `(code_version, config_hash, protocol_id, site_id, user_id, revision_digest, acl_digest, query_key, site_filing_digest)` 联合生成 SHA-256 截断键；任意一项变更即自动绕过旧缓存。其中 `revision_digest` 取**站点实际采用版本**（已备案新版或仍有效旧版），`site_filing_digest` 覆盖该站点全部备案的状态、版本与绑定指纹，暂停/撤回/备案完成都会立即改变缓存键。
- 台账导出采用同目录临时文件写入、`fsync` 落盘、`os.replace` 原子替换，确保异常中断不产生半写 JSON。
