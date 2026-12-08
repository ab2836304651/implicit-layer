# 宿主适配契约

> 内隐层的核心只认 **JSON 文件 + 纯函数**。接一个新宿主，只需要实现本文的四个能力边界。
> 不要在核心代码里判断「这是 QQ 还是 DSH」——所有宿主差异都在适配器里消化。

---

## 1. 数据契约

### 1.1 输入：体验事件（ExperienceEvent）

每轮一条，JSONL。最小字段：

```json
{
  "schema_version": 1,
  "id": "evt_…",
  "at": "2026-12-08T21:40:00+08:00",
  "scene": "group|private|event",
  "context": "会话/群标识（宿主自定，核心不解析）",
  "happened": "入站内容摘要",
  "my_action": "角色做了什么/说了什么"
}
```

完整 schema：`schema/experience_event.schema.json`。可选字段（`participants`、`planner`、`reply`、
`evidence`、`privacy`）宿主可以照填；核心只依赖上面 6 个。

**硬要求**：`happened` / `my_action` 必须是**原始或忠实摘要**——`detect` 的逐字 quote 核对建立在这两个字段上。
如果宿主压缩过度，指认会被漏掉。

### 1.2 输出 A：经验条目（SelfKnowledge）

派生句写进宿主已有的经验库；核心与宿主共用同一份 schema（`schema/self_knowledge.schema.json`）。

最小字段：`id / situation / situation_tags / scope=situated / tendency / evidence[≥2] / count / confidence / status`。

**反标签化**：`situation` 必须含情境；`tendency` 不得含解释词（因为/所以/内心/渴望/害怕/…）。

### 1.3 输出 B：叙事提案（NarrativeProposal）

核心只**构造内容**，不写叙事文件、不发布。字段参考 `schema/narrative_proposal.schema.json`：

```json
{
  "proposal_id": "prop_…",
  "kind": "IDENTITY|RELATIONSHIP|DREAM|DARK",
  "append_line": "只能一行，不能含换行",
  "quote": "主人原话（逐字）",
  "quote_source": {"session": "…", "message_id": "…", "at": "…"},
  "evidence": ["evt_…", "exp_…"],
  "status": "pending",
  "applied_revision": null
}
```

`kind` 永远不含 `MISSION` / `REDLINE`——这是代码层拒绝的第一道。

---

## 2. 提案链适配：实现 4 个函数

在宿主的 `proposal_store.py`（或等价模块）里提供：

```python
def sha256_file(path) -> str: ...
def build_proposal(*, persona_id, kind, perspective, append_line, quote,
                   quote_source, evidence, file_sha256_before, rationale=None,
                   proposal_id=None, created_at=None) -> dict: ...
def write_proposal(data_dir, persona_id, proposal) -> Path: ...
def find_proposal(data_dir, persona_id, proposal_id) -> tuple[Path, dict]: ...
```

要求：

- `build_proposal` 返回 `status="pending"` 的提案，**不写盘**；
- `write_proposal` 写盘但不改叙事文件；同名提案默认不覆盖；
- `find_proposal` 返回 `(path, proposal)`；`integrate` 只认 `status="approved"` 且
  `applied_revision` 非空的提案；
- **批准不在本仓发生**：面板、命令、PR review 都行，但必须由人触发。

参考实现：`demo/host_stub/proposal_store.py`（约 100 行，文件系统版）。

> 如果宿主已有人格版本机制（例如 dsh-laputa 的 revision / proposal / panel），
> **直接复用宿主那套**，不要为了「统一」再造第二套版本源。

---

## 3. 注入契约

### 3.1 允许注入

- 经验库里的派生句（`situation` + `tendency`）；
- 关系档案 / 群氛围（如果宿主有）；
- 事实路标（如果宿主有）。

### 3.2 禁止注入（MUST NEVER）

- `implicit_sealed.jsonl` 的任何原文；
- `hypothesis_speculative`（「可能与…有关」）；
- `conditioning` / `similarity_basis`（v0.1 字段，定义上就不可读）；
- 任何指向内隐档案的检索入口、工具、MCP、面板搜索框。

代码层「不注入」不等于「模型读不到」。只有**不提供读取通道**才算隔离。

### 3.3 怎么验证隔离

1. 全仓搜索：宿主注入源码 / prompt 模板里不得出现 `implicit_sealed`、`implicit_layer`、
   `hypothesis_speculative`、`conditioning`、`similarity_basis`；
2. 运行时快照：任取一轮 planner/replyer 快照，确认没有内隐原文片段；
3. 把 `implicit_sealed.jsonl` 改名后跑一轮，行为应完全不变（证明没有隐式读取）。

---

## 4. 宿主能力映射

| 能力 | 内隐层需要 | maibot（参考来源） | DSH（大湿侧） | Claude Code（示例） |
|---|---|---|---|---|
| 事件采集 | 每轮一条 JSONL | maisaka after_response hooks | agent 消息流 | session transcript + hooks |
| 注入点 | 一个文本块 | 合成 user 消息 | systemPrompt PromptSection | hook additionalContext |
| 主人身份 | `IMPLICIT_OWNER_ID` / role | 消息库 user_id | subject id | 用户配置 |
| 消息核对 | excerpt → 原文 | `mai_messages` 表 | session store | transcript |
| 提案链 | 4 个函数 | qqq_laputa proposal_store | dsh-laputa proposal API | 文件 + git commit/PR |
| 叙事存储 | 只读哈希 | qqq.laputa persona | `$DSH_HOME/laputa/` | CLAUDE.md / persona 文件 |
| 模型 | OpenAI 兼容 | model_catalog.toml | DSH 模型服务 | 宿主自带的模型调用 |

**注意**：Claude Code 类宿主的「审批」天然是 git（人 commit / PR review），
这反而满足「只有人批准」；但它没有常驻面板，适合研究与实验，不适合 QQ 常驻陪伴。

---

## 5. Fork 验收清单

clone 后按顺序打勾：

- [ ] `python implicit_layer.py --self-test` → `PASS=60 FAIL=0 SKIP=0`
- [ ] `python demo/run_demo.py` → 全链路 PASS
- [ ] 采集器能写出一条符合 schema 的事件，且带 `speaker_id` / `speaker_is_owner`
- [ ] 发言人身份未核实时按「非主人」处理（不得默认主人）
- [ ] 派生经验能进入宿主经验库，且注入快照里能看到
- [ ] `implicit_sealed.jsonl` 不在任何注入/检索路径
- [ ] 提案能生成，但未经人批准时叙事文件哈希不变
- [ ] 批准后 revision 递增，且可回滚
- [ ] 内隐原文、推测、conditioning 不出现在任何 prompt 快照里

做到这 8 条，才算把这层接上了；只跑通 60/60 只证明核心逻辑没坏。
