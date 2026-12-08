# implicit-layer

一个**宿主无关**的「内隐旁路」骨架：把角色反复出现、却还没被说破的行为模式存进模型读不到的档案；
只把剥掉原因的行为倾向交给经验库影响说话；等有人当面指出，才允许生成一句承认，交给人批准后并入叙事。

> 这是工程模拟，不是心理学研究，也不声称 AI 有潜意识。
> 它的目标只有一个：让「恍然大悟」有一个真实的外部触发源，而不是模型自导自演。

---

## 不是什么（先看边界）

1. **不是生物潜意识**：没有神经机制，只模拟行为与叙事层。
2. **不是加密提示词**：内隐原文从不进入任何 prompt；模型不是「看不到密文」，而是**根本没拿到**。
3. **不是阴影（DARK）**：这里只是「未召回的存档」，门槛低于阴影，也永远不会自动写进叙事。
4. **不是自动人格修改**：承认之后仍要人批准；本仓不提供自动发布路径。

---

## 快速开始

要求：Python ≥ 3.11（用到 `tomllib`），无第三方依赖。

```bash
git clone <this-repo> implicit-layer
cd implicit-layer

# 1. 离线自检（60 项：33 核心 + 19 EC + 5 发言者/消息源，不需要模型、不需要宿主）
python implicit_layer.py --self-test

# 2. 离线全链路 demo（build → detect → awaken → 人工批准 → integrate）
python demo/run_demo.py
```

预期输出：

```text
结果：PASS=60 FAIL=0 SKIP=0
结果：demo 全链路 PASS（build → detect → awaken → approve → integrate）
```

自检包含 **33 项核心 + 19 条 EC（情绪条件化型）用例 + 5 项发言者/消息源断言**（共 60 个断言）。

demo 数据全部是合成的（`demo/data/events.jsonl`），不含任何真实聊天记录。

---

## 四步机制

| 步骤 | 做什么 | 落点 |
|---|---|---|
| **内隐** | 从体验流找 ≥3 次反复出现、且未被经验库覆盖的行为模式；存证据 + 可选推测（标 speculative） | `implicit_sealed.jsonl`（**永不注入**） |
| **行为** | 把模式剥成「情境-倾向」派生句，写进经验库 | `self_knowledge.jsonl`（宿主已有的注入链） |
| **触发** | 扫入站消息，检测「有人明确指出这个模式」；逐字核对 quote | `detect` 子命令 |
| **觉察/和解** | 生成一句第一人称承认（只承认行为、不解释原因），构造提案；人批准后标记 integrated | `awaken` / `integrate` |

```text
sealed ──detect──→ surfaced ──awaken──→ awakened ──批准后 integrate──→ integrated
   │                   │                    │
   └─────retired───────┴───(行为无变化)──→ performative
```

---

## 作为麦麦插件安装

本仓根目录同时是一个 MaiBot 插件（`plugin.py` + `_manifest.json`），自包含运行：

1. 从麦麦插件中心安装，或把整个仓复制到
   `…/modules/MaiBot/plugins/github.ab2836304651.implicit_layer/`；
2. 复制 `config.example.toml` 为 `config.toml`（**不要提交**），至少填写：
   - `[plugin] owner_user_id`：你的 user_id（confirm / relabel / approve 只认这个 ID）；
   - `[llm]`：OpenAI 兼容端点、Key、模型名（build / detect / awaken 需要模型）；
3. 重启麦麦或热重载插件；
4. 在 QQ 里发 `/implicit status`。

常用命令：

```text
/implicit status                  # 计数、数据目录、定时开关
/implicit build [天]              # 体验流 → 内隐候选（默认 3 天）
/implicit detect [天]             # 检测「有人指出模式」
/implicit list                    # 列出内隐条目（不含原文细节）
/implicit awaken                  # 为 surfaced 条目生成承认 + 提案
/implicit approve <prop_id>       # 主人批准（只改本地提案状态）
/implicit integrate <prop_id>     # 批准后关闭条目
/implicit confirm <imp_id>        # 主人确认 EC 的 conditioning
/implicit relabel <imp_id> <habit|emotional_conditioning>
```

**自包含说明**：

- 插件自己挂 hook 采集最小体验流，不依赖 `qqq.self`；
- 提案默认写到插件数据目录的 `proposals/`，`/implicit approve` 只改本地提案状态，
  **不会修改任何人的人格文件**；
- 如果已安装 `qqq.laputa`，把 `[data] laputa_dir` 指向它的插件目录，即可复用它的提案链/面板。

## 目录

```text
implicit_layer.py          主程序（纯标准库；路径/模型/主人身份全部可配置）
plugin.py                  麦麦插件入口（hook 采集 + /implicit 命令）
_manifest.json             麦麦插件清单（manifest v2）
implicit_proposal_store.py 插件内置的本地提案链（文件系统）
config.example.toml        插件配置示例（复制为 config.toml，不要提交）
schema/                    输入事件、经验库、叙事提案三份 JSON Schema
demo/
  data/events.jsonl        合成体验流（4 条：3 条模式证据 + 1 条触发）
  fixtures/                build / awaken 的离线模型响应
  host_stub/               参考适配器：最小 proposal_store（本地 JSON）
  run_demo.py              全链路离线演示与断言
docs/
  design.md                机制、阈值、状态机、已知限制
  host-contract.md         适配契约：事件/经验/提案/注入/隔离
```

---

## 接入一个宿主（fork 指南）

只需要做四件事，**不要改内隐层的核心规则**：

1. **采集事件**：每轮写一条 `ExperienceEvent` 到 JSONL（字段见 `schema/experience_event.schema.json`）。
   最低需要 `id / at / scene / context / happened / my_action`。
2. **提供注入链**：只注入经验库里的派生句；**MUST NEVER** 注入 `implicit_sealed.jsonl`、
   `hypothesis_speculative`、`conditioning`、`similarity_basis`。
3. **提供提案链**：实现 `docs/host-contract.md` 里的 4 个函数，或直接复用宿主已有的提案 API。
   批准必须由人完成，本仓不自动批准、不自动发布。
4. **配置路径与模型**（环境变量，全部可选）：

| 变量 | 用途 | 默认 |
|---|---|---|
| `IMPLICIT_DATA_DIR` | 数据目录（events / knowledge / sealed） | `<repo>/data` |
| `IMPLICIT_EVENTS` | 体验流路径 | `$IMPLICIT_DATA_DIR/events.jsonl` |
| `IMPLICIT_KNOWLEDGE` | 经验库路径 | `$IMPLICIT_DATA_DIR/self_knowledge.jsonl` |
| `IMPLICIT_IMPLICIT` | 内隐档案路径 | `$IMPLICIT_DATA_DIR/implicit_sealed.jsonl` |
| `IMPLICIT_HOST_PLUGIN_DIR` | 宿主插件目录（内含 `proposal_store.py`） | `demo/host_stub` |
| `IMPLICIT_HOST_DATA_DIR` | 宿主人格/提案数据目录 | `demo/host_stub/data` |
| `IMPLICIT_MESSAGES_DB` | 宿主消息库（逐字核对 quote 用） | `$IMPLICIT_DATA_DIR/messages.db` |
| `IMPLICIT_OWNER_ID` | 主人 ID（用于把触发原话对回真实消息） | 空（不认主人，保守） |
| `IMPLICIT_OWNER_ROLE` | 主人角色名 | `owner` |
| `IMPLICIT_LLM_BASE_URL` / `_API_KEY` / `_MODEL` | 模型端点 | 未设置则必须用 `--llm-fixture` |

> 大多数参数也可以直接用命令行覆盖（`--events` / `--knowledge` / `--out` / `--db` / `--plugin-dir` 等）。

### 宿主差异提醒

- **注入形态**：有的宿主是系统提示段（DSH 的 PromptSection），有的是插一条消息（maibot）。
  内隐层只产出**文本块**，怎么挂由适配器决定；不要把某一种宿主的插入逻辑写进核心。
- **叙事版本**：如果宿主已有人格版本/提案/回滚（例如 dsh-laputa），直接用它。
  本仓的 `narrative_proposal` 只是字段参考，不是第二套版本机制。
- **身份与场景**：核心不解析群号/会话 ID 的格式；`scene/context` 由适配器填好再传。

完整契约见 [`docs/host-contract.md`](docs/host-contract.md)。

---

## 硬规则（MUST / MUST NEVER）

- **MUST** 让每条内隐记录都能点回真实事件；quote 必须逐字，校验不过一律拒绝。
- **MUST** 只让人批准叙事变更；`MISSION` / `REDLINE` 永不进 AI 提案。
- **MUST** 保持内隐档案与注入面隔离：代码层「不注入」不等于「模型读不到」，
  **MUST NEVER** 提供任何读取 `implicit_sealed.jsonl` 的工具 / MCP / 检索入口。
- **MUST NEVER** 让模型写「为什么」（因果、内心、渴望、阴影、潜意识等解释词）。
- **MUST NEVER** 把推测当事实、把内隐原文写进提案正文或经验句。

---

## 已知差距（诚实声明）

- 已实现 **v0.1 两类模式**：`habit`（跨时间/跨场景）与 `emotional_conditioning`（结构判据 + 人工确认）；
  60/60 自检覆盖 33 项核心 + 19 条 EC + 5 项发言者/消息源断言。
- **未实现**：`threat` 压制熟练行为、生成参数层（设计 §2.7.8/§2.7.9，属 v2 候选）。
- `build` 的产出可能在同一批事件上漂移（模型每次选的模式可能不同）；v0.1 靠按天跑 + 相似度合并收敛。
- `detect` 只看事件摘要（`happened`），不是原始消息；可能漏掉被压缩的指认。
- 群聊说话人身份依赖宿主消息库；对不上就按「非主人」处理（保守，会漏触发）。
- EC 的「情境是否真的类似」「反应是否真的异常」**不由机器判定**；结构校验只保证证据纪律，
  必须靠 `confirm` 由人确认。

---

## 来源与许可

本项目是从 [麦麦（MaiBot）](https://github.com/Mai-with-u/MaiBot) 陪伴 Agent 的自我层研究中抽出的可移植骨架，
设计受 [diva-dsh](https://github.com/ProjectViVy/diva-dsh) 的「所有权 / 提案审批 / 版本回滚 / 失败关闭」启发。
MIT License，见 [`LICENSE`](LICENSE)。
