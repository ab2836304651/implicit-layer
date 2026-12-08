# 内隐旁路（implicit-layer）

> 给长期陪伴的 AI 角色加一层「不摆在桌上的观察本」。
> 她先有反应，但说不出为什么；反复出现的模式被封存；只有被人当面说破、并且人批准，才写进自我叙事。

这是一个**宿主无关**的自我记录骨架：可以独立跑，也可以作为麦麦（MaiBot）插件安装。
它不是聊天机器人，也不是一套人格提示词——它挂在宿主 Agent 旁边，负责「记住她是怎么变成她的」。

---

## 30 秒看懂

1. 每轮对话记成一条**体验事件**（谁、在什么场景、发生了什么、她怎么回应）；
2. 从反复出现的行为里提炼**「在什么情境下我倾向怎么做」**，写进经验库，影响下一次说话；
3. **「为什么这样」和原始证据**存进模型读不到的旁路档案，永不注入；
4. 有人当面指出 → 生成一句承认 → **人批准** → 才写进叙事。

```text
体验流 ──沉淀──→ 经验库 ──影响──→ 下一次说话
   │
   └──旁路──→ 内隐档案（模型读不到）
                  │ 有人当面说破
                  ▼
             一句承认 ──人批准──→ 自我叙事（可回滚）
```

---

## 为什么做这个（用心理学的话说）

这不是「给 AI 装一个潜意识」，而是借三个真实的心理学概念，做一套可验证的工程骨架：

| 心理学概念 | 在系统里对应什么 | 工程上怎么落 |
|---|---|---|
| **程序性记忆 vs 陈述性记忆**（会骑车 ≠ 说得出怎么骑） | 角色先有反应，但说不出原因 | 经验句影响行为；「为什么」永不注入 |
| **经典条件化**（一次强负性事件后，类似情境触发异常反应） | 情绪条件化型模式 | `emotional_conditioning`：证据 ≥2、时间顺序、跨会话、人工确认 |
| **叙事身份**（人用故事整合「我是谁」） | 被说破并批准后的自我叙事 | 提案只能追加一行；人批准；版本可回滚 |

它对应的是传统「知情意」三分——**认知、情感、意志**（不是「认知、情感、意义」）：

- **认知**：经验按情境被检索，而不是每轮从零演一个角色；
- **情感**：条件化路径记录「类似情境再次出现时的异常反应」；
- **意志**：批准后的叙事不是一句抽象的「意义」，而是她选择承认、并承诺往哪走；版本可回滚。

> 说明：第三块在工程上落成「叙事身份」，它接近意志/承诺，但不是严格的意志心理学模型；
> 这里只借三分法做结构，不声称等价。

> **边界**：这是行为层与叙事层的**工程模拟**，不是生物潜意识，也不声称 AI 有内心。
> 心理学在这里是设计骨架，不是「AI 真的有潜意识」的证明。

---

## 30 秒跑起来

要求：Python ≥ 3.11，无第三方依赖。

```bash
git clone https://github.com/ab2836304651/implicit-layer
cd implicit-layer

# 1. 离线自检（60 项：33 核心 + 19 EC + 5 发言者/消息源）
python implicit_layer.py --self-test

# 2. 离线全链路 demo（不依赖模型、不依赖聊天宿主）
python demo/run_demo.py
```

预期：

```text
结果：PASS=60 FAIL=0 SKIP=0
结果：demo 全链路 PASS（build → detect → awaken → approve → integrate）
```

demo 数据全部是合成的，不含任何真实聊天记录。

---

## 装进麦麦（作为插件）

本仓根目录同时是一个 **MaiBot 插件**（`plugin.py` + `_manifest.json`），自包含运行：

1. 从麦麦插件中心安装（已提交审核），或把整个仓复制到
   `…/modules/MaiBot/plugins/github.ab2836304651.implicit_layer/`；
2. 复制 `config.example.toml` 为 `config.toml`（**不要提交**），至少填写：

   | 配置 | 作用 |
   |---|---|
   | `[plugin] owner_user_id` | 你的 user_id；confirm / relabel / approve 只认这个 ID |
   | `[llm]` | OpenAI 兼容端点、Key、模型名；build / detect / awaken 需要模型 |

3. 重启麦麦或热重载插件；
4. 在 QQ 里发 `/implicit status`。

常用命令：

| 命令 | 作用 |
|---|---|
| `/implicit status` | 计数、数据目录、定时开关 |
| `/implicit build [天]` | 体验流 → 内隐候选（默认 3 天） |
| `/implicit detect [天]` | 检测「有人指出模式」 |
| `/implicit list` | 列出内隐条目（不含原文细节） |
| `/implicit awaken` | 为 surfaced 条目生成承认 + 提案 |
| `/implicit approve <id>` | 主人批准（只改本地提案状态） |
| `/implicit integrate <id>` | 批准后关闭条目 |
| `/implicit confirm <id>` | 主人确认 EC 的 conditioning |
| `/implicit relabel <id> <type>` | 主人改模式类型 |

**自包含说明**：

- 插件自己挂 hook 采集最小体验流，不依赖 `qqq.self`；
- 提案默认写到插件数据目录的 `proposals/`；`approve` 只改本地状态，**不会修改任何人的人格文件**；
- 如果已安装 `qqq.laputa`，把 `[data] laputa_dir` 指向它的插件目录，即可复用它的提案链。

---

## 接入其他宿主

核心只认 **JSONL + 纯函数**。接一个新宿主，只需要实现 `docs/host-contract.md` 里的八个能力：

事件采集、当前场景、消息核对、人格文件、注入、提案、模型、时间。

宿主差异提醒：

- **注入形态**：DSH 是系统提示段（`PromptSection`），麦麦是插一条消息；核心只产出文本块，怎么挂由适配器决定。
- **叙事版本**：如果宿主已有人格版本/提案/回滚（例如 `dsh-laputa`），直接用它，不要再造第二套。
- **身份**：核心不解析群号/会话 ID；`speaker_id` / `speaker_is_owner` 由适配器核实后传入，缺失按「非主人」处理。

---

## 目录

```text
implicit_layer.py          主程序（纯标准库；路径/模型/主人身份全部可配置）
plugin.py                  麦麦插件入口（hook 采集 + /implicit 命令）
_manifest.json             麦麦插件清单（manifest v2）
implicit_proposal_store.py 插件内置的本地提案链（文件系统）
config.example.toml        插件配置示例（复制为 config.toml，不要提交）
schema/                    体验事件、经验库、叙事提案三份 JSON Schema
demo/                      合成事件 + 离线 fixtures + 全链路演示
docs/design.md             机制、阈值、状态机、已知限制
docs/host-contract.md      适配契约：事件/经验/提案/注入/隔离
FORK.md                    给 fork 的人：停在哪、为什么停、还剩什么
```

---

## 硬规则

- **MUST** 让每条内隐记录都能点回真实事件；quote 必须逐字，校验不过一律拒绝。
- **MUST** 只让人批准叙事变更；`MISSION` / `REDLINE` 永不进 AI 提案。
- **MUST** 把发言者身份交给宿主核实；缺失或未核实一律按「非主人」处理，不默认主人。
- **MUST NEVER** 提供任何读取 `implicit_sealed.jsonl` 的工具 / MCP / 检索入口。
- **MUST NEVER** 让模型写「为什么」（因果、内心、渴望、阴影、潜意识等解释词）。
- **MUST NEVER** 把推测当事实、把内隐原文写进提案正文或经验句。

---

## 已知边界

- **不是生物潜意识**，也没有神经机制；只模拟行为与叙事层。
- **不是自动人格修改**：承认之后仍要人批准；本仓不提供自动发布路径。
- **EC 的「情境是否真的类似」「反应是否真的异常」不由机器判定**；结构校验只保证证据纪律，必须靠 `confirm` 由人确认。
- **未实现**：`threat` 压制熟练行为、生成参数层、EC 自动语义相似判定。
- **数据少**：生产环境只有少量封存条目与经验；长期行为是否真的变化，还没有盲评数据。

---

## 给 fork 的人

如果你打算接手或改造成 DSH / Claude Code 适配：先读 [`FORK.md`](FORK.md)。
里面写了我们停在哪、为什么停、还剩哪些问题，以及哪些边界不要为了「跑通」而放宽。

完整的设计方法包（五类记录、三条链、全部 schemas、多 agent playbook）在
[`companion-self-layer`](https://github.com/ab2836304651/companion-self-layer)；
本仓是其中的内隐层参考实现。

---

## 许可

MIT，见 [`LICENSE`](LICENSE)。设计受 [diva-dsh](https://github.com/ProjectViVy/diva-dsh) 的
「所有权 / 提案审批 / 版本回滚 / 失败关闭」启发。
