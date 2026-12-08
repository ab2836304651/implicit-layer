# -*- coding: utf-8 -*-
"""内隐层骨架 v0：内隐 → 行为 → 觉察 → 和解。

这是什么（以及不是什么）
------------------------
一个可独立运行、可移植到任意聊天宿主的「内隐旁路」参考实现：

    1. 内隐层：反复出现的行为模式，连同原始证据 + 「可能与什么有关」的推测，
       存在一个**永不注入提示词**的旁路档案里；
    2. 行为层：只把剥离了解释与来源的「情境-倾向」派生句写进经验库，
       由宿主已有的注入链带动行为，内隐原文不进 prompt；
    3. 触发：对话里有人**明确指出**这个模式（例如「你每次都把话头丢回去」）；
    4. 觉察/和解：为被说破的模式生成一句第一人称承认，走宿主的叙事提案链，
       由人批准后内隐条目标记 integrated，不再触发。

诚实边界（写在代码里，防止后来者当真）：
- 这不是生物潜意识，也不是「藏在模型里」的秘密；模型从头到尾读不到内隐档案原文。
- hypothesis_speculative 只是「可能与……有关」的观察性猜测，机械层强制剥离心理因果词；
  它永不注入、永不进入提案正文。角色可以承认「我确实会这样」，但不能被喂「我为什么这样」。
- 所有证据必须能点回真实事件、quote 必须逐字；校验不过一律拒绝，不静默兜底。

数据流：
    events.jsonl             （宿主采集，只读）
        ↓ build
    implicit_sealed.jsonl    （本脚本，永不注入）
        ↓ detect（→ surfaced）
    proposals/<persona>/     （宿主提案链，等人工批准）
        ↓ integrate（批准后）
    implicit_sealed.jsonl 状态 integrated

本文件不绑定任何具体宿主：路径、模型端点、主人身份都走环境变量或命令行参数。
默认值指向仓库内 `data/` 与 `demo/host_stub/`，为了 clone 后能直接跑 demo。

用法：
    python implicit_layer.py build  [--days 3] [--dry-run] [--out ...]
    python implicit_layer.py detect [--days 3] [--dry-run]
    python implicit_layer.py awaken [--dry-run] [--proposal-data-dir ...]
    python implicit_layer.py integrate --proposal-id prop_...
    python implicit_layer.py list
    python implicit_layer.py --self-test
    python demo/run_demo.py          # 全链路离线演示

退出码：0 = 正常；1 = 产出未通过自检（未写入）；2 = 输入/配置致命错误；
        3 = 模型判定没有可写入的条目。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

try:  # Windows 控制台默认编码可能不是 UTF-8
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

ROOT = Path(__file__).resolve().parent
# 数据目录：默认仓库内 data/；宿主接入时用 IMPLICIT_DATA_DIR 指到自己的运行时。
DATA_DIR = Path(os.environ.get("IMPLICIT_DATA_DIR") or ROOT / "data")
# 兼容旧宿主：显式设置 MAIBOT_RUNTIME_ROOT 时才启用其模型目录回退。
_LEGACY_ROOT = os.environ.get("MAIBOT_RUNTIME_ROOT")
MAIBOT = Path(_LEGACY_ROOT) if _LEGACY_ROOT else None

EVENTS_DEFAULT = Path(os.environ.get("IMPLICIT_EVENTS") or DATA_DIR / "events.jsonl")
KNOWLEDGE_DEFAULT = Path(
    os.environ.get("IMPLICIT_KNOWLEDGE") or DATA_DIR / "self_knowledge.jsonl"
)
OUT_DEFAULT = Path(
    os.environ.get("IMPLICIT_IMPLICIT") or DATA_DIR / "implicit_sealed.jsonl"
)
PLUGIN_DIR_DEFAULT = Path(
    os.environ.get("IMPLICIT_HOST_PLUGIN_DIR") or ROOT / "demo" / "host_stub"
)
PLUGIN_DATA_DEFAULT = Path(
    os.environ.get("IMPLICIT_HOST_DATA_DIR") or ROOT / "demo" / "host_stub" / "data"
)
DB_DEFAULT = Path(os.environ.get("IMPLICIT_MESSAGES_DB") or DATA_DIR / "messages.db")

# 主人身份：ID 用于把触发原话对回真实消息；角色名用于「只有主人指出才算数」。
# 不设默认 ID —— 没有配置时宁可不认，也不猜。
OWNER_ID = os.environ.get("IMPLICIT_OWNER_ID", "").strip()
OWNER_ROLE = os.environ.get("IMPLICIT_OWNER_ROLE", "owner").strip() or "owner"
OWNER_QQ_DEFAULT = OWNER_ID

MAX_EVENTS = 400
MAX_INPUT_CHARS = 24_000
MIN_EVIDENCE = 3
MAX_IMPLICIT_PER_BUILD = 3
SIM_MERGE_PATTERN = 0.82
SIM_COVERED_SITUATION = 0.85
SIM_COVERED_TENDENCY = 0.70
COOLDOWN_DAYS = 14
GLOBAL_AWAKEN_COOLDOWN_DAYS = 7  # 全局：7 天内最多一次「承认注入」，保护稳定系统
DEEP_MIN_DAYS = 14               # 「深刻」：证据至少跨 14 天
DEEP_MIN_EVENTS = 3
DEEP_MIN_SCENES = 2              # 跨 ≥2 场景或 ≥2 会话
SCENES = ("group", "private", "event")

# 两类模式（v0.1）。单值；旧记录缺字段一律按 habit 处理。
PATTERN_TYPES = ("habit", "emotional_conditioning")
EC_MIN_EVIDENCE = 2              # 1 conditioning + ≥1 response
EC_MAX_PER_BUILD = 1             # 每次 build 最多新增 1 条 EC 候选（防钻低证据门槛）
EC_SEVERITY_SIGNALS = (
    "blame",                 # 指责 / 否定人格
    "threat",                # 威胁 / 驱逐 / 拉黑 / 退群
    "relationship_rupture",  # 关系断裂（绝交 / 分手 / 不再理）
    "public_conflict",       # 公开冲突 / 被围攻
    "humiliation",           # 公开羞辱
)
EC_REACTION_TYPES = ("avoid", "shorten", "emotion_word", "defense", "silence")
EC_INDEPENDENT_SECONDS = 3600    # response 与 conditioning 同 context 时，至少相隔 1 小时
# 模型不得用「我很受伤」这类自述充当严重度证据；严重度只看事件。
EC_SELF_REPORT_WORDS = (
    "我很受伤", "我很难过", "我害怕", "我委屈", "我很痛苦", "我受伤了",
    "我很难受", "我心寒", "我很崩溃", "我受不了",
)
# similarity_basis 只写可观测相似点（同一角色/权威/话题/互动模式/群），
# 不禁「角色」这类中性词；只禁因果与心理词。
SIMILARITY_FORBIDDEN = (
    "因为", "所以", "之所以", "是因为", "内心", "渴望", "害怕", "恐惧",
    "阴影", "创伤", "潜意识", "压抑", "依恋", "缺乏安全感",
)

# 认知风格倾向（内隐通过行为与认知风格体现；不用精神分析标签）
STYLE_HINTS = (
    "attention_shifting",    # 注意分配/转移
    "deep_processing",       # 加工深度
    "response_inhibition",   # 反应抑制（先接住还是先反驳）
    "cognitive_flexibility", # 认知灵活性（换话题/换方式）
    "threat_sensitivity",    # 威胁敏感
    "novelty_seeking",       # 新奇寻求
    "social_approach",       # 社会趋近
)
STATUSES = (
    "sealed",        # 已封存，未被人指出
    "surfaced",      # 刚被指出，尚未生成承认
    "awakened",      # 已生成承认 + 叙事提案，等主人批准
    "integrated",    # 已批准并入叙事，不再触发
    "performative",  # 觉察后行为无变化（人工判定，防表演）
    "retired",       # 人工废弃
)
TRIGGER_HINTS = (
    "每次", "总是", "天天", "老是", "又", "从来", "是不是", "你这",
    "难怪", "原来你", "你就是", "又来了", "怎么老", "一问就", "一被",
    "老爱", "习惯性", "改不了", "就爱",
)
NOISE_PREFIXES = ("[表情包", "[事件-", "[image]", "[图片]", "[语音]", "[视频]", "[文件]", "[回复")

# 反标签化：与 T4 同一套口径。
GLOBAL_ATTRIBUTE_PATTERNS = [
    r"我是(一个|个|那种|一名|一位)",
    r"我这个人",
    r"我天生",
    r"我本质上",
    r"我的性格",
    r"我的人格",
    r"我总是",
    r"我一向",
    r"我永远",
    r"我从来(都|不)",
    r"我从不",
]
GLOBAL_ATTRIBUTE_RE = re.compile("|".join(GLOBAL_ATTRIBUTE_PATTERNS))
SITUATION_MARKERS = ("在", "当", "时", "被", "每", "有人", "遇到", "聊到", "谈到", "问", "提")

# 派生经验句（行为层）里禁止出现的解释词：行为句只写「倾向」，不写「为什么」。
EXPLAIN_WORDS = (
    "因为", "所以", "之所以", "是因为", "内心", "渴望", "害怕", "恐惧",
    "阴影", "童年", "创伤", "潜意识", "压抑", "依恋", "匮乏", "安全感",
    "动机", "愿望", "想要", "需要被", "投射", "防御机制",
)
# 推测字段（不注入）额外允许相关性措辞，但仍禁止内心独白与因果断言。
HYPOTHESIS_FORBIDDEN = (
    "因为", "所以", "之所以", "是因为", "角色", "内心", "渴望",
    "害怕", "恐惧", "阴影", "创伤", "潜意识", "压抑", "依恋", "缺乏安全感",
)

AWAKENING_EMPTY_PHRASES = (
    "我学到了", "我明白了", "我意识到自己成长了", "恍然大悟", "我悟了",
)


class Fatal(Exception):
    """输入/配置错误，退出码 2。"""


class InvalidOutput(Exception):
    """产出未通过自检，退出码 1。"""


# ---------------------------------------------------------------- 基础工具


def now_local() -> datetime:
    return datetime.now().astimezone()


def parse_time(value: str | None, *, end: bool = False) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            when = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if when.tzinfo is None:
        when = when.astimezone()
    if end and len(text) <= 10:  # 只给日期时，算到当天末尾
        when = when + timedelta(days=1) - timedelta(microseconds=1)
    return when


def iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def truncate(text: Any, limit: int) -> str:
    value = str(text or "").strip().replace("\r", " ")
    if len(value) > limit:
        return value[:limit] + "…"
    return value


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a or "", b or "").ratio()


def char_bigrams(text: str) -> set[str]:
    chars = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text or "")
    return {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def atomic_write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for record in records:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_toml(path: Path) -> dict:
    import tomllib

    with open(path, "rb") as fh:
        return tomllib.load(fh)


def get_llm_config() -> tuple[str, str, str]:
    """模型端点：优先环境变量；只有显式设置 MAIBOT_RUNTIME_ROOT 时才回退旧宿主目录。

    环境变量：
        IMPLICIT_LLM_BASE_URL / IMPLICIT_LLM_API_KEY / IMPLICIT_LLM_MODEL
    离线演示与自检不需要模型，使用 --llm-fixture。
    """
    base_url = os.environ.get("IMPLICIT_LLM_BASE_URL", "").strip()
    api_key = os.environ.get("IMPLICIT_LLM_API_KEY", "").strip()
    model_name = os.environ.get("IMPLICIT_LLM_MODEL", "").strip()
    if base_url and api_key and model_name:
        return base_url.rstrip("/"), api_key, model_name

    if MAIBOT is not None:
        catalog_path = MAIBOT / "host" / "model_catalog.toml"
        if not catalog_path.is_file():
            raise Fatal(f"MAIBOT_RUNTIME_ROOT 下找不到模型目录：{catalog_path}")
        catalog = load_toml(catalog_path)
        providers = {p["name"]: p for p in catalog.get("api_providers", [])}
        models = catalog.get("models", [])
        chosen = models[0] if models else None
        if not chosen:
            raise Fatal("找不到可用模型")
        provider = providers.get(chosen.get("api_provider"))
        if not provider:
            raise Fatal(f"找不到 provider：{chosen.get('api_provider')}")
        return provider["base_url"].rstrip("/"), provider["api_key"], chosen["model_identifier"]

    raise Fatal(
        "未配置模型：请设置 IMPLICIT_LLM_BASE_URL / IMPLICIT_LLM_API_KEY / IMPLICIT_LLM_MODEL，"
        "或使用 --llm-fixture 离线运行"
    )


def call_llm(
    prompt: str, *, fixture: Path | None = None, temperature: float = 0.4
) -> dict:
    """调用 LLM；--llm-fixture 时读本地 JSON，便于离线复现与自检。"""
    if fixture is not None:
        return json.loads(Path(fixture).read_text(encoding="utf-8"))
    base_url, api_key, model = get_llm_config()
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    text = data["choices"][0]["message"]["content"]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{[\s\S]*\}", text)
        if not match:
            raise
        return json.loads(match.group(0))


# ---------------------------------------------------------------- 读素材


def is_selfcheck_event(event: dict) -> bool:
    text = " ".join(
        str(event.get(key) or "") for key in ("happened", "my_action", "decision_text")
    )
    return "自检" in text or "可忽略" in text


def load_events(
    path: Path,
    cutoff: datetime | None = None,
    limit: int = MAX_EVENTS,
    *,
    include_selfcheck: bool = False,
) -> list[dict]:
    if not path.is_file():
        raise Fatal(f"体验流不存在：{path}")
    events: list[dict] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            print(f"[warn] events 第 {lineno} 行不是 JSON：{exc}")
            continue
        if not isinstance(event, dict) or not event.get("id"):
            continue
        if not include_selfcheck and is_selfcheck_event(event):
            continue
        when = parse_time(event.get("at"))
        if cutoff is not None and when is not None and when < cutoff:
            continue
        if not (event.get("happened") or event.get("my_action")):
            continue
        events.append(event)
    events.sort(key=lambda e: str(e.get("at", "")))
    return events[-limit:]


def project_event(event: dict) -> dict[str, Any]:
    return {
        "id": event.get("id"),
        "at": event.get("at"),
        "scene": event.get("scene"),
        "context": event.get("context"),
        "participants": event.get("participants") or [],
        "happened": truncate(event.get("happened"), 400),
        "my_action": truncate(event.get("my_action"), 400),
        "tool_calls": (event.get("planner") or {}).get("tool_calls") or [],
    }


def load_knowledge(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    records: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("id"):
            records.append(record)
    return records


def load_implicit(path: Path) -> tuple[list[dict], list[str]]:
    """读取内隐档案。失败关闭：文件非空却一行都解析不出时拒绝覆盖。"""
    records: list[dict] = []
    errors: list[str] = []
    if not path.exists():
        return records, errors
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return records, errors
    for lineno, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"第 {lineno} 行不是合法 JSON：{exc}")
            continue
        problems = validate_implicit_record(record)
        if problems:
            errors.append(f"第 {lineno} 行不合规：{'；'.join(problems)}")
            continue
        records.append(record)
    if errors and not records:
        raise Fatal(f"内隐档案无法解析，拒绝覆盖：{path}（{errors[0]}）")
    return records, errors


def validate_implicit_record(record: Any) -> list[str]:
    if not isinstance(record, dict):
        return ["不是对象"]
    problems: list[str] = []
    if record.get("schema_version") != 1:
        problems.append("schema_version 必须为 1")
    if not re.match(r"^imp_[A-Za-z0-9_-]+$", str(record.get("id") or "")):
        problems.append("id 非法")
    if record.get("status") not in STATUSES:
        problems.append("status 非法")
    pattern = record.get("pattern")
    if not isinstance(pattern, str) or not (2 <= len(pattern) <= 500):
        problems.append("pattern 长度越界")
    ptype = record.get("pattern_type") or "habit"
    if ptype not in PATTERN_TYPES:
        problems.append(f"pattern_type 非法：{ptype!r}")
    min_evidence = EC_MIN_EVIDENCE if ptype == "emotional_conditioning" else MIN_EVIDENCE
    events = record.get("source_events")
    if not isinstance(events, list) or len(events) < min_evidence:
        problems.append(f"source_events 少于 {min_evidence} 条")
    derived = record.get("derived")
    if not isinstance(derived, dict) or not derived.get("situation") or not derived.get("tendency"):
        problems.append("derived 缺 situation/tendency")
    if ptype == "emotional_conditioning":
        conditioning = record.get("conditioning")
        if not isinstance(conditioning, dict):
            problems.append("EC 缺 conditioning 块")
        else:
            event_id = str(conditioning.get("event_id") or "")
            if not event_id or not any(
                str(item.get("id")) == event_id for item in (events or [])
            ):
                problems.append("conditioning.event_id 不在 source_events 里")
            if not str(conditioning.get("quote") or "").strip():
                problems.append("conditioning.quote 为空")
            signals = conditioning.get("severity_signals")
            if not isinstance(signals, list) or not signals:
                problems.append("conditioning.severity_signals 为空")
        if not str(record.get("similarity_basis") or "").strip():
            problems.append("EC 缺 similarity_basis")
    return problems


# ---------------------------------------------------------------- 校验与清洗


def _depth_habit(record: dict) -> dict[str, Any]:
    events = record.get("source_events") or []
    times = [parse_time(item.get("at")) for item in events if item.get("at")]
    times = [when for when in times if when is not None]
    span_days = (
        round((max(times) - min(times)).total_seconds() / 86400, 1)
        if len(times) >= 2
        else 0.0
    )
    scenes = {str(item.get("scene")) for item in events if item.get("scene")}
    contexts = {str(item.get("context")) for item in events if item.get("context")}
    deep = (
        span_days >= DEEP_MIN_DAYS
        and len(events) >= DEEP_MIN_EVENTS
        and (len(scenes) >= DEEP_MIN_SCENES or len(contexts) >= DEEP_MIN_SCENES)
    )
    return {
        "grade": "deep" if deep else "provisional",
        "reason": "" if deep else "insufficient_depth",
        "path": "habit",
        "span_days": span_days,
        "events": len(events),
        "scenes": len(scenes),
        "contexts": len(contexts),
    }


def _depth_emotional_conditioning(record: dict) -> dict[str, Any]:
    events = record.get("source_events") or []
    times = [parse_time(item.get("at")) for item in events if item.get("at")]
    times = [when for when in times if when is not None]
    span_days = (
        round((max(times) - min(times)).total_seconds() / 86400, 1)
        if len(times) >= 2
        else 0.0
    )
    scenes = {str(item.get("scene")) for item in events if item.get("scene")}
    contexts = {str(item.get("context")) for item in events if item.get("context")}
    base = {
        "path": "emotional_conditioning",
        "span_days": span_days,
        "events": len(events),
        "scenes": len(scenes),
        "contexts": len(contexts),
    }
    problems = _ec_structure_problems(record)
    if problems:
        return {"grade": "provisional", "reason": problems[0], **base}
    conditioning = record.get("conditioning") or {}
    if conditioning.get("confirmed_by") != OWNER_ROLE or not conditioning.get("confirmed_at"):
        return {"grade": "provisional", "reason": "awaiting_human_confirmation", **base}
    return {"grade": "deep", "reason": "", **base}


def compute_depth(record: dict) -> dict[str, Any]:
    """两条路径：habit（跨时间+跨场景）与 emotional_conditioning（结构+人工确认）。"""
    ptype = record.get("pattern_type") or "habit"
    if ptype == "habit":
        return _depth_habit(record)
    if ptype == "emotional_conditioning":
        return _depth_emotional_conditioning(record)
    return {
        "grade": "provisional",
        "reason": "unknown_pattern_type",
        "path": "unknown",
        "span_days": 0.0,
        "events": len(record.get("source_events") or []),
        "scenes": 0,
        "contexts": 0,
    }


def _text_of(event: dict) -> str:
    return "\n".join(
        str(event.get(key) or "") for key in ("happened", "my_action")
    )


def _valid_quote(quote: str, event: dict) -> bool:
    return bool(quote) and quote in _text_of(event)


def _hypothesis_is_clean(text: str) -> tuple[bool, str]:
    if not text:
        return True, ""
    if len(text) > 500:
        return False, "hypothesis 过长"
    for word in HYPOTHESIS_FORBIDDEN:
        if word in text:
            return False, f"hypothesis 含禁用词：{word}"
    return True, ""


def _no_ngram_leak(needle: str, haystack: str, n: int = 8) -> bool:
    """needle 的任意 n 字连续片段不得出现在 haystack 里（防内隐文本泄漏进公开句）。"""
    needle = (needle or "").strip()
    if len(needle) < n:
        return needle not in (haystack or "")
    for i in range(len(needle) - n + 1):
        if needle[i : i + n] in (haystack or ""):
            return False
    return True


def _parse_when(value: Any) -> datetime | None:
    return parse_time(str(value)) if value else None


def _ec_structure_problems(record: dict) -> list[str]:
    """EC 结构判据（设计 §2.7.4）。返回问题列表；空 = 结构通过。

    只查角色、时间、场景、字面依据；不验证「两个情境是否真的类似」——
    那由 similarity_basis + 人工 confirm 承担。
    """
    problems: list[str] = []
    if record.get("pattern_type") != "emotional_conditioning":
        return ["pattern_type 不是 emotional_conditioning"]
    tags = record.get("pattern_tags") or {}
    scene = tags.get("scene")
    room = tags.get("room")
    events = record.get("source_events") or []
    conditioning = record.get("conditioning") or {}

    cond_items = [e for e in events if e.get("role") == "conditioning"]
    resp_items = [e for e in events if e.get("role") == "response"]
    if not cond_items:
        problems.append("缺 role=conditioning 的事件")
    if not resp_items:
        problems.append("缺 role=response 的事件")

    cond_id = str(conditioning.get("event_id") or "")
    main = next((e for e in cond_items if str(e.get("id")) == cond_id), None)
    if main is None:
        problems.append("conditioning.event_id 不在 conditioning 证据里")
    elif str(conditioning.get("quote") or "") != str(main.get("quote") or ""):
        problems.append("conditioning.quote 与主事件 evidence quote 不一致")

    signals = conditioning.get("severity_signals")
    if not isinstance(signals, list) or not signals:
        problems.append("severity_signals 为空")
    else:
        bad = [str(s) for s in signals if s not in EC_SEVERITY_SIGNALS]
        if bad:
            problems.append(f"severity_signals 非法：{bad}")
    severity_basis = str(conditioning.get("severity_basis") or "")
    for word in EC_SELF_REPORT_WORDS:
        if word in severity_basis:
            problems.append("severity 用了自述感受，不是事件依据")
            break

    cond_times = [t for t in (_parse_when(e.get("at")) for e in cond_items) if t is not None]
    cond_time = max(cond_times) if cond_times else None
    cond_ctx = str((cond_items[0].get("context") if cond_items else "") or "")
    resp_contexts = {str(e.get("context")) for e in resp_items}
    for item in resp_items:
        rid = str(item.get("id"))
        if rid == cond_id or any(str(e.get("id")) == rid for e in cond_items):
            problems.append("同一事件不能既当条件化又当反应")
            break
        if str(item.get("reaction_type") or "") not in EC_REACTION_TYPES:
            problems.append(f"response.reaction_type 非法：{item.get('reaction_type')!r}")
            break
        when = _parse_when(item.get("at"))
        if when is not None and cond_time is not None and when <= cond_time:
            problems.append("response 必须严格晚于所有 conditioning 事件")
            break
        if str(item.get("context") or "") == cond_ctx and when is not None and cond_time is not None:
            if (when - cond_time).total_seconds() < EC_INDEPENDENT_SECONDS:
                problems.append("response 与 conditioning 同会话且不足 1 小时（同场即时反应）")
                break
        if scene and item.get("scene") != scene:
            problems.append(f"response 场景 {item.get('scene')} ≠ 记录场景 {scene}")
            break
    if room and resp_items and str(room) not in resp_contexts:
        problems.append(f"response 里没有所标主会话：{room}")

    if len({str(e.get("id")) for e in events}) < EC_MIN_EVIDENCE:
        problems.append(f"EC 证据不足 {EC_MIN_EVIDENCE} 条")
    sim = str(record.get("similarity_basis") or "").strip()
    if not sim:
        problems.append("similarity_basis 为空")
    else:
        for word in SIMILARITY_FORBIDDEN:
            if word in sim:
                problems.append(f"similarity_basis 含因果/心理词「{word}」")
                break
    return problems


def _evidence_item(item: Any, events_by_id: dict[str, dict], *, ec: bool) -> tuple[dict | None, str]:
    """清洗一条证据；EC 额外保留 role / reaction_type。"""
    if isinstance(item, str):
        item = {"id": item, "quote": ""}
    if not isinstance(item, dict):
        return None, "证据不是对象"
    evt_id = str(item.get("id") or "").strip()
    quote = str(item.get("quote") or "").strip()
    if not evt_id.startswith("evt_") or evt_id not in events_by_id:
        return None, f"证据 ID 不存在（疑似编造）：{evt_id!r}"
    if not _valid_quote(quote, events_by_id[evt_id]):
        return None, f"证据 quote 不是事件 {evt_id} 的逐字片段"
    source_event = events_by_id[evt_id]
    cleaned = {
        "id": evt_id,
        "at": source_event.get("at"),
        "quote": quote,
        "scene": source_event.get("scene"),
        "context": source_event.get("context"),
    }
    if ec:
        role = str(item.get("role") or "").strip()
        if role not in ("conditioning", "response"):
            return None, f"EC 证据 role 非法：{role!r}"
        cleaned["role"] = role
        if role == "response":
            reaction = str(item.get("reaction_type") or "").strip()
            if reaction not in EC_REACTION_TYPES:
                return None, f"response.reaction_type 非法：{reaction!r}"
            cleaned["reaction_type"] = reaction
    return cleaned, ""


def validate_candidate(
    raw: Any,
    events_by_id: dict[str, dict],
    knowledge: list[dict],
) -> tuple[dict | None, list[str], str]:
    """校验模型给出的一条内隐候选。返回 (清洗后候选, 警告, 拒绝原因)。"""
    warnings: list[str] = []
    if not isinstance(raw, dict):
        return None, warnings, "候选不是对象"

    pattern = str(raw.get("pattern") or "").strip()
    tags = raw.get("pattern_tags")
    hypothesis = raw.get("hypothesis_speculative")
    cues = raw.get("cues")
    derived = raw.get("derived_experience")
    evidence = raw.get("evidence")
    ptype = str(raw.get("pattern_type") or "habit").strip()
    if ptype not in PATTERN_TYPES:
        return None, warnings, f"pattern_type 非法：{ptype!r}"
    ec = ptype == "emotional_conditioning"

    if not (2 <= len(pattern) <= 500):
        return None, warnings, "pattern 长度越界"
    if GLOBAL_ATTRIBUTE_RE.search(pattern):
        return None, warnings, "pattern 是全局属性句（反标签化拒绝）"
    if not any(marker in pattern for marker in SITUATION_MARKERS):
        return None, warnings, "pattern 不是情境描述"

    if not isinstance(tags, dict) or tags.get("scene") not in SCENES:
        return None, warnings, "pattern_tags.scene 非法"
    scene = tags["scene"]
    room = tags.get("room") if isinstance(tags.get("room"), str) else None
    topic = tags.get("topic") if isinstance(tags.get("topic"), str) else None

    if not isinstance(derived, dict):
        return None, warnings, "缺 derived_experience（行为层没有落点）"
    situation = str(derived.get("situation") or "").strip()
    tendency = str(derived.get("tendency") or "").strip()
    if not (2 <= len(situation) <= 500) or not (2 <= len(tendency) <= 500):
        return None, warnings, "derived situation/tendency 长度越界"
    if GLOBAL_ATTRIBUTE_RE.search(situation) or GLOBAL_ATTRIBUTE_RE.search(tendency):
        return None, warnings, "derived 是全局属性句"
    if not any(marker in situation for marker in SITUATION_MARKERS):
        return None, warnings, "derived.situation 不是情境描述"
    for word in EXPLAIN_WORDS:
        if word in tendency:
            return None, warnings, f"derived.tendency 含解释词「{word}」：行为句必须只写倾向"
    if tendency == pattern:
        return None, warnings, "derived.tendency 与 pattern 完全相同"

    if not isinstance(cues, list) or not cues:
        return None, warnings, "cues 缺失"
    clean_cues: list[str] = []
    for cue in cues[:8]:
        cue = str(cue or "").strip()
        if not cue or len(cue) > 20 or " " in cue:
            continue
        if cue not in clean_cues:
            clean_cues.append(cue)
    if not clean_cues:
        return None, warnings, "cues 全部非法"

    min_evidence = EC_MIN_EVIDENCE if ec else MIN_EVIDENCE
    if not isinstance(evidence, list) or len(evidence) < min_evidence:
        return None, warnings, f"证据不足 {min_evidence} 条"
    clean_evidence: list[dict] = []
    seen: dict[str, str] = {}
    for raw_item in evidence:
        cleaned_item, reason = _evidence_item(raw_item, events_by_id, ec=ec)
        if cleaned_item is None:
            return None, warnings, reason
        evt_id = cleaned_item["id"]
        role = cleaned_item.get("role", "")
        if evt_id in seen:
            if ec and role != seen[evt_id]:
                return None, warnings, "同一事件不能既当条件化又当反应"
            continue
        seen[evt_id] = role
        clean_evidence.append(cleaned_item)
    if len(clean_evidence) < min_evidence:
        return None, warnings, f"去重后证据不足 {min_evidence} 条"

    if ec:
        conditioning_raw = raw.get("conditioning")
        if not isinstance(conditioning_raw, dict):
            return None, warnings, "EC 缺 conditioning 块"
        conditioning = {
            "event_id": str(conditioning_raw.get("event_id") or ""),
            "quote": str(conditioning_raw.get("quote") or "").strip(),
            "severity_signals": list(conditioning_raw.get("severity_signals") or []),
            "severity_basis": str(conditioning_raw.get("severity_basis") or ""),
            "confirmed_by": None,
            "confirmed_at": None,
            "reason": "",
        }
        similarity_basis = str(raw.get("similarity_basis") or "").strip()
        if not similarity_basis:
            return None, warnings, "EC 缺 similarity_basis"
        cleaned = {
            "pattern_type": ptype,
            "pattern": pattern,
            "pattern_tags": {
                "scene": scene,
                **({"room": str(room)} if room else {}),
                **({"topic": str(topic)} if topic else {}),
            },
            "hypothesis_speculative": None,  # 下面统一清洗
            "style_hint": [],
            "cues": clean_cues,
            "derived": {"situation": situation, "tendency": tendency},
            "source_events": clean_evidence,
            "conditioning": conditioning,
            "similarity_basis": similarity_basis,
        }
        problems = _ec_structure_problems(cleaned)
        if problems:
            return None, warnings, problems[0]
        # 派生句与承认句都不得泄漏 conditioning 原文 / 相似性说明。
        for label, text in (("derived.situation", situation), ("derived.tendency", tendency)):
            if not _no_ngram_leak(conditioning["quote"], text):
                return None, warnings, f"{label} 与 conditioning.quote 存在 8 字连续重叠（泄漏）"
            if not _no_ngram_leak(similarity_basis, text):
                return None, warnings, f"{label} 与 similarity_basis 存在 8 字连续重叠（泄漏）"
    else:
        scenes = {events_by_id[e["id"]].get("scene") for e in clean_evidence}
        if scenes != {scene}:
            return None, warnings, f"证据跨场景：{sorted(scenes)} vs 标签 {scene}"
        if room:
            contexts = {str(events_by_id[e["id"]].get("context")) for e in clean_evidence}
            if str(room) not in contexts:
                return None, warnings, f"证据里没有所标主群/会话：{room}（实际 {sorted(contexts)}）"
        cleaned = {
            "pattern_type": "habit",
            "pattern": pattern,
            "pattern_tags": {
                "scene": scene,
                **({"room": str(room)} if room else {}),
                **({"topic": str(topic)} if topic else {}),
            },
            "hypothesis_speculative": None,
            "style_hint": [],
            "cues": clean_cues,
            "derived": {"situation": situation, "tendency": tendency},
            "source_events": clean_evidence,
        }

    hypothesis_text = str(hypothesis).strip() if hypothesis else ""
    if hypothesis_text:
        clean, reason = _hypothesis_is_clean(hypothesis_text)
        if not clean:
            warnings.append(f"推测字段已丢弃：{reason}")
            hypothesis_text = ""

    # 内隐推测不得以 8 字连续片段泄漏进派生经验句或 pattern。
    if hypothesis_text and not _no_ngram_leak(hypothesis_text, tendency):
        warnings.append("推测字段已丢弃：与派生经验句存在连续片段重叠（防泄漏）")
        hypothesis_text = ""
    cleaned["hypothesis_speculative"] = hypothesis_text or None

    # 已被经验库覆盖的模式不重复建档。
    for record in knowledge:
        sit = str(record.get("situation") or "")
        ten = str(record.get("tendency") or "")
        if (
            similarity(situation, sit) >= SIM_COVERED_SITUATION
            and similarity(tendency, ten) >= SIM_COVERED_TENDENCY
        ):
            return None, warnings, f"已被经验条目覆盖：{record.get('id')}"

    style_hint: list[str] = []
    raw_styles = raw.get("style_hint")
    if isinstance(raw_styles, list):
        for item in raw_styles[:2]:
            value = str(item or "").strip()
            if value in STYLE_HINTS and value not in style_hint:
                style_hint.append(value)
    cleaned["style_hint"] = style_hint

    return cleaned, warnings, ""


# ---------------------------------------------------------------- build

BUILD_PROMPT_HEAD = """你在为一个角色做「内隐档案」。这不是人格设定，也不是给这个角色的提示词，而是一份**角色不直接读到**的旁路观察档。

## 与经验库的分工
- 经验库写「在什么情境下我倾向怎么做」，会注入这个角色的提示词，直接影响说话。
- 内隐档案存：反复出现的模式 + 原始证据 + 「可能与什么有关」的推测 + 还没被说破的状态。
- 行为层只使用派生经验句（derived_experience），它必须剥离所有解释、来源、心理词；内隐原文永不注入。

## 硬规则（违反整条作废）
1. 只记录 ≥3 次反复出现的模式；单次事件、一次性情绪不算。
2. 不要重复「现有经验库」已经覆盖的模式。
3. pattern 必须第一人称、包含情境（在…时/当…/被…），禁止「我是 X」式全局属性。
4. hypothesis_speculative 可选，宁缺毋滥：只写「可能与……有关」的相关性猜测，
   禁止内心独白、因果断言，禁止出现「因为/所以/角色/渴望/害怕/恐惧/潜意识」等词；
   不确定就填 null。
5. derived_experience.situation 用情境描述；.tendency 只写可观察的倾向，
   禁止任何解释词（因为/所以/内心/渴望/害怕/阴影/潜意识/动机/愿望/想要…）。
6. cues 是**别人**可能用来**指出这个模式**的 3–8 个口语短词/短语（如「甩锅」「你每次都」「又来了」「你怎么老这样」）。不要抄角色自己说过的话，要写「别人会怎么指出这个角色」。
6.1 style_hint 可选：从以下认知风格枚举里选 1–2 个，只选确实有行为证据的，宁缺毋滥：
   attention_shifting（注意转移）/ deep_processing（加工深度）/ response_inhibition（反应抑制）/
   cognitive_flexibility（认知灵活性）/ threat_sensitivity（威胁敏感）/ novelty_seeking（新奇寻求）/
   social_approach（社会趋近）。不要写精神分析标签。
7. evidence 选 3–6 条真实事件，每条必须带该事件里的逐字 quote（来自「入站」或「我的动作」）。
8. 最多 3 条，宁缺毋滥。找不到就输出 {"implicits": []}。

## 两类模式（v0.1）
9. `pattern_type` 二选一：
   - `habit`：同一情境-倾向反复出现（证据 ≥3、跨 ≥14 天）；
   - `emotional_conditioning`：单次或少数**强负性事件**之后，类似情境出现**异常反应**
     （证据 ≥2：1 条 conditioning + ≥1 条 response）。不确定就写 `habit`。
10. `emotional_conditioning` 必须同时给出：
   - `conditioning`：`event_id`、与证据逐字一致的 `quote`、`severity_signals`；
   - ≥1 条 `role="response"` 的证据，带 `reaction_type`。
11. `severity_signals` 只能从这五类里选：`blame`（指责/否定人格）、`threat`（威胁/驱逐/拉黑/退群）、
    `relationship_rupture`（关系断裂）、`public_conflict`（公开冲突/被围攻）、`humiliation`（公开羞辱）。
    **MUST NEVER** 用「我很受伤/我很难过/我害怕/我委屈」这类自述当严重度证据；严重度看事件，不看感受报告。
12. `similarity_basis` 只写可观测的相似点（同一角色/权威、同一话题、同一互动模式、同一群/会话），
    不写因果、不写内心；该字段永不注入。
13. `response` 必须**严格晚于**所有 conditioning 事件；与 conditioning 同会话时须相隔 ≥1 小时；
    response 的 scene 必须等于 `pattern_tags.scene`，room 必须出现在 response 的 context 里。
14. `emotional_conditioning` 每次最多 1 条；habit 仍最多 3 条。

## 现有经验库（别重复）
"""

BUILD_PROMPT_TAIL = """
## 输出（只输出 JSON）
{
  "implicits": [
    {
      "pattern_type": "habit",
      "pattern": "在…时，我倾向…（第一人称观察句）",
      "pattern_tags": {"scene": "group|private|event", "room": "会话标识可省略", "topic": "话题类型"},
      "hypothesis_speculative": "可能与…有关（可 null）",
      "cues": ["甩锅", "你每次都", "又来了"],
      "derived_experience": {"situation": "在…时", "tendency": "我倾向…"},
      "evidence": [{"id": "evt_…", "quote": "逐字片段"}]
    },
    {
      "pattern_type": "emotional_conditioning",
      "pattern": "在类似…的情境再次出现时，我倾向…",
      "pattern_tags": {"scene": "group", "room": "会话标识", "topic": "话题类型"},
      "hypothesis_speculative": null,
      "cues": ["你每次都", "又来了"],
      "derived_experience": {"situation": "在…时", "tendency": "我倾向…"},
      "conditioning": {
        "event_id": "evt_…",
        "quote": "与下方证据逐字一致",
        "severity_signals": ["blame", "public_conflict"],
        "severity_basis": "主事件里的字面依据（不是感受自述）"
      },
      "similarity_basis": "同一类权威、同一话题、同一互动模式",
      "evidence": [
        {"id": "evt_…", "quote": "逐字片段", "role": "conditioning"},
        {"id": "evt_…", "quote": "逐字片段", "role": "response", "reaction_type": "shorten"}
      ]
    }
  ]
}
"""


def build_prompt(
    events: list[dict], knowledge: list[dict], existing: list[dict]
) -> str:
    lines = [BUILD_PROMPT_HEAD]
    if not knowledge:
        lines.append("（空）")
    for record in knowledge[:50]:
        lines.append(
            f"- [{record.get('id')}] 情境：{truncate(record.get('situation'), 200)}"
            f"｜倾向：{truncate(record.get('tendency'), 200)}"
        )
    lines.append("\n## 已封存的内隐条目（相同模式请合并证据，不要重复新建）")
    if not existing:
        lines.append("（空）")
    for record in existing[:30]:
        lines.append(
            f"- [{record.get('id')}] {truncate(record.get('pattern'), 200)}"
        )
    lines.append("\n## 体验事件（只能从这里选 evidence）")
    for index, event in enumerate(events, 1):
        projected = project_event(event)
        lines.append(
            f"[E{index}] id={projected['id']} at={projected['at']} "
            f"scene={projected['scene']} context={projected['context']} "
            f"入站={truncate(projected['happened'], 400)} "
            f"我的动作={truncate(projected['my_action'], 400)}"
        )
    lines.append(BUILD_PROMPT_TAIL)
    return "\n".join(lines)


def make_implicit_id(candidate: dict) -> str:
    key = "|".join(
        [
            candidate["pattern"],
            candidate["pattern_tags"].get("scene", ""),
            candidate["pattern_tags"].get("room", ""),
            candidate["derived"]["situation"],
        ]
    )
    return "imp_" + sha256_text(key)[:16]


def merge_implicit(
    existing: list[dict], accepted: list[dict], now: datetime
) -> tuple[list[dict], list[str]]:
    """新候选并入内隐档案。同模式合并证据；保留既有状态、类型与推测，不覆盖。"""
    notes: list[str] = []
    records = [dict(record) for record in existing]
    for candidate in accepted:
        cand_type = candidate.get("pattern_type") or "habit"
        match = None
        for record in records:
            if (
                similarity(candidate["pattern"], record.get("pattern", "")) >= SIM_MERGE_PATTERN
                and record.get("pattern_tags", {}).get("scene")
                == candidate["pattern_tags"].get("scene")
                and record.get("pattern_tags", {}).get("room")
                == candidate["pattern_tags"].get("room")
            ):
                match = record
                break
        if match is not None:
            rec_type = match.get("pattern_type") or "habit"
            known = {e["id"] for e in match.get("source_events", [])}
            added = 0
            for item in candidate["source_events"]:
                if item["id"] not in known:
                    match["source_events"].append(item)
                    added += 1
            match["updated_at"] = iso(now)
            if cand_type != rec_type:
                # 合并不覆盖类型：保留既有类型，交人工决定是否 relabel。
                match.setdefault("revisions", []).append(
                    {
                        "at": iso(now),
                        "by": "system",
                        "reason": f"类型冲突：候选为 {cand_type}，保留 {rec_type}；新增 {added} 条证据待人工 relabel",
                    }
                )
                notes.append(
                    f"类型冲突 {match['id']}：候选 {cand_type} / 既有 {rec_type}，保留既有类型（+{added} 证据）"
                )
            else:
                match.setdefault("revisions", []).append(
                    {
                        "at": iso(now),
                        "by": "system",
                        "reason": f"合并 {added} 条新证据（build）",
                    }
                )
                notes.append(f"合并到 {match['id']}：+{added} 证据")
            match["depth"] = compute_depth(match)
            continue
        record = {
            "schema_version": 1,
            "id": make_implicit_id(candidate),
            "created_at": iso(now),
            "updated_at": iso(now),
            "status": "sealed",
            "pattern_type": cand_type,
            "pattern": candidate["pattern"],
            "pattern_tags": candidate["pattern_tags"],
            "hypothesis_speculative": candidate["hypothesis_speculative"],
            "hypothesis_policy": "never_injected",
            "style_hint": candidate.get("style_hint") or [],
            "cues": candidate["cues"],
            "derived": {
                "situation": candidate["derived"]["situation"],
                "tendency": candidate["derived"]["tendency"],
                "exp_id": None,
            },
            "source_events": candidate["source_events"],
            "trigger": {
                "status": "none",
                "evt_id": None,
                "quote": None,
                "by": None,
                "at": None,
                "detector": None,
                "cooldown_until": None,
            },
            "awakening": None,
            "integration": None,
            "revisions": [],
        }
        if cand_type == "emotional_conditioning":
            record["conditioning"] = candidate["conditioning"]
            record["similarity_basis"] = candidate["similarity_basis"]
        record["depth"] = compute_depth(record)
        records.append(record)
        notes.append(f"新建 {record['id']}：{candidate['pattern'][:40]}")
    return records, notes


def experience_from_implicit(record: dict, now: datetime) -> dict:
    evidence = [item["id"] for item in record["source_events"]]
    times = [parse_time(item.get("at")) for item in record["source_events"]]
    times = [t for t in times if t is not None]
    first_seen = iso(min(times)) if times else iso(now)
    last_seen = iso(max(times)) if times else iso(now)
    return {
        "schema_version": 1,
        "id": "exp_" + sha256_text(record["id"])[:16],
        "situation": record["derived"]["situation"],
        "situation_tags": {
            key: value
            for key, value in record["pattern_tags"].items()
            if key in ("scene", "room", "target", "topic")
        },
        "scope": "situated",
        "tendency": record["derived"]["tendency"],
        "exceptions": [],
        "evidence": evidence,
        "count": len(evidence),
        "first_seen": first_seen,
        "last_seen": last_seen,
        "confidence": "observed",
        "status": "active",
        "created_at": iso(now),
        "updated_at": iso(now),
    }


def emit_experiences(path: Path, records: list[dict], now: datetime) -> list[str]:
    """把内隐条目的派生句写进经验库（T4 同款 schema）。已存在同 id 则跳过。"""
    existing = load_knowledge(path)
    known_ids = {record.get("id") for record in existing}
    notes: list[str] = []
    new_records: list[dict] = []
    for record in records:
        if record.get("status") in ("retired",):
            continue
        exp = experience_from_implicit(record, now)
        if exp["id"] in known_ids:
            record["derived"]["exp_id"] = exp["id"]
            continue
        # 保守去重：情境与倾向都与已有经验高度相似时不重复写。
        duplicated = any(
            similarity(exp["situation"], str(r.get("situation") or "")) >= SIM_COVERED_SITUATION
            and similarity(exp["tendency"], str(r.get("tendency") or "")) >= SIM_COVERED_TENDENCY
            for r in existing
        )
        if duplicated:
            notes.append(f"跳过 {record['id']}：派生句已被现有经验覆盖")
            continue
        new_records.append(exp)
        record["derived"]["exp_id"] = exp["id"]
        notes.append(f"写经验 {exp['id']} ← {record['id']}")
    if new_records:
        atomic_write_jsonl(path, existing + new_records)
    return notes


def run_build(args) -> int:
    now = parse_time(args.now) or now_local()
    cutoff = now - timedelta(days=args.days)
    events = load_events(Path(args.events), cutoff, args.max_events)
    events_by_id = {str(event["id"]): event for event in events}
    knowledge = load_knowledge(Path(args.knowledge))
    existing, errors = load_implicit(Path(args.out))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    print(
        f"素材：事件 {len(events)} 条、经验 {len(knowledge)} 条、已封存 {len(existing)} 条，"
        f"窗口 {args.days} 天"
    )
    if not events:
        raise Fatal("窗口内没有可用事件")

    prompt = build_prompt(events, knowledge, existing)
    print(f"prompt {len(prompt)} 字（上限 {MAX_INPUT_CHARS}），模型输出最多 {MAX_IMPLICIT_PER_BUILD} 条")
    raw = call_llm(prompt, fixture=Path(args.llm_fixture) if args.llm_fixture else None)
    candidates = raw.get("implicits") if isinstance(raw, dict) else None
    if not isinstance(candidates, list):
        raise Fatal("模型输出缺少 implicits 数组")

    accepted: list[dict] = []
    rejected: list[tuple[str, str]] = []
    ec_accepted = 0
    for candidate in candidates[:MAX_IMPLICIT_PER_BUILD]:
        cleaned, warnings, reason = validate_candidate(candidate, events_by_id, knowledge)
        for warning in warnings:
            print(f"[warn] {warning}")
        if cleaned is None:
            rejected.append((truncate(candidate.get("pattern") if isinstance(candidate, dict) else candidate, 60), reason))
            continue
        if cleaned.get("pattern_type") == "emotional_conditioning":
            if ec_accepted >= EC_MAX_PER_BUILD:
                rejected.append((truncate(cleaned.get("pattern"), 60), "本轮 EC 已达上限（每次 build 最多 1 条）"))
                continue
            ec_accepted += 1
        accepted.append(cleaned)

    print(f"\n候选：接受 {len(accepted)}，拒绝 {len(rejected)}")
    for pattern, reason in rejected:
        print(f"  ✗ {pattern} ← {reason}")
    if not accepted:
        print("没有可写入的内隐条目。")
        return 3

    records, notes = merge_implicit(existing, accepted, now)
    for note in notes:
        print(f"  · {note}")

    if args.dry_run:
        if args.emit_experience:
            print("[dry-run] 未写经验库（--emit-experience 被 dry-run 抑制）。")
        print("\n[dry-run] 未写盘。")
        return 0
    if args.emit_experience:
        freeze = Path(args.knowledge).parent / BEHAVIOR_FREEZE_NAME
        if freeze.exists():
            print(f"[frozen] 行为层已冻结（{freeze}），跳过写经验库；删除该文件可解冻。")
        else:
            for note in emit_experiences(Path(args.knowledge), records, now):
                print(f"  · {note}")
    atomic_write_jsonl(Path(args.out), records)
    print(f"\n已写入：{args.out}（{len(records)} 条）")
    return 0


# ---------------------------------------------------------------- detect


def _prescreen_messages(events: list[dict], records: list[dict], limit: int = 30) -> list[dict]:
    """规则预筛：只保留可能「指出某个模式」的入站消息，省 LLM token。"""
    cues = []
    for record in records:
        cues.extend(record.get("cues") or [])
    cue_bigrams: set[str] = set()
    for cue in cues:
        cue_bigrams |= char_bigrams(cue)
    picked: list[dict] = []
    for event in events:
        text = str(event.get("happened") or "").strip()
        if len(text) < 4:
            continue
        if text.startswith(NOISE_PREFIXES):
            continue
        if "（无新入站" in text or "自检" in text:
            continue
        hint = any(word in text for word in TRIGGER_HINTS)
        cue_hit = bool(char_bigrams(text) & cue_bigrams)
        if not (hint or cue_hit):
            continue
        picked.append(event)
    return picked[-limit:]


DETECT_PROMPT = """你在做「被说破检测」：判断对话里有没有人**明确指出**某个角色的内隐行为模式。

内隐条目（她不读这些，你只做匹配）：
{records}

候选消息（入站摘要；只能从这些里选）：
{messages}

判定规则：
1. 只有「对方直接指出/质问/拿这个模式打趣」才算 hit；普通提到话题不算。
2. quote 必须是候选消息里的逐字片段，不得改写。
3. 宁缺毋滥；不确定就不报。
4. 每条内隐条目最多报一次。

输出 JSON：
{{"hits": [{{"implicit_id": "imp_…", "evt_id": "evt_…", "quote": "逐字片段", "reason": "一句话"}}]}}
没有就输出 {{"hits": []}}。
"""


def judge_triggers(
    sealed: list[dict], events: list[dict], fixture: Path | None = None
) -> tuple[list[dict], list[dict]]:
    """预筛 + LLM 判定，返回 (hits, 预筛消息)。不修改任何状态。"""
    messages = _prescreen_messages(events, sealed)
    if not messages:
        return [], []
    record_lines = []
    for record in sealed[:10]:
        record_lines.append(
            f"- id={record['id']} pattern={record['pattern']} cues={'、'.join(record.get('cues') or [])}"
        )
    message_lines = []
    for index, event in enumerate(messages, 1):
        message_lines.append(
            f"[M{index}] evt_id={event['id']} at={event.get('at')} "
            f"scene={event.get('scene')} context={event.get('context')} "
            f"入站={truncate(event.get('happened'), 400)}"
        )
    prompt = DETECT_PROMPT.format(
        records="\n".join(record_lines), messages="\n".join(message_lines)
    )
    raw = call_llm(prompt, fixture=fixture)
    hits = raw.get("hits") if isinstance(raw, dict) else None
    if not isinstance(hits, list):
        raise Fatal("模型输出缺少 hits 数组")
    return hits, messages


def apply_trigger(
    record: dict, event: dict, quote: str, speaker: str, now: datetime, detector: str
) -> None:
    """封存条目 → surfaced；写入触发证据与冷却。"""
    record["status"] = "surfaced"
    record["trigger"] = {
        "status": "detected",
        "evt_id": event["id"],
        "quote": quote,
        "by": speaker,
        "at": iso(now),
        "detector": detector,
        "cooldown_until": iso(now + timedelta(days=COOLDOWN_DAYS)),
        "reason": "",
    }
    record["updated_at"] = iso(now)
    record.setdefault("revisions", []).append(
        {
            "at": iso(now),
            "by": "system",
            "reason": f"被说破：{truncate(quote, 60)}（speaker={speaker}）",
        }
    )


def run_detect(args) -> int:
    now = parse_time(args.now) or now_local()
    cutoff = now - timedelta(days=args.days)
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    sealed = [record for record in records if record.get("status") == "sealed"]
    if not sealed:
        print("没有 sealed 状态的内隐条目，无需检测。")
        return 0

    events = load_events(Path(args.events), cutoff, args.max_events)
    hits, messages = judge_triggers(
        sealed, events, Path(args.llm_fixture) if args.llm_fixture else None
    )
    print(f"sealed {len(sealed)} 条；预筛出候选消息 {len(messages)} 条；命中 {len(hits)} 条")
    if not messages:
        print("没有值得检测的入站消息。")
        return 0

    events_by_id = {str(event["id"]): event for event in events}
    records_by_id = {record["id"]: record for record in records}
    applied = 0
    advanced_deep = False
    for hit in hits[:10]:
        if not isinstance(hit, dict):
            continue
        record = records_by_id.get(str(hit.get("implicit_id")))
        event = events_by_id.get(str(hit.get("evt_id")))
        quote = str(hit.get("quote") or "").strip()
        if record is None or record.get("status") != "sealed":
            print(f"  ✗ 跳过：implicit_id 无效或状态已变：{hit.get('implicit_id')}")
            continue
        if event is None or not _valid_quote(quote, event):
            print(f"  ✗ 跳过：quote 不是该消息的逐字片段：{quote!r}")
            continue
        current = parse_time((record.get("trigger") or {}).get("cooldown_until"))
        if current is not None and current > now:
            print(f"  ✗ 跳过 {record['id']}：冷却中（到 {iso(current)}）")
            continue
        speaker = args.trigger_by
        if speaker == "event":
            # 只用事件里已验证的发言者；缺失/未核实一律按其他人处理（保守，不默认主人）。
            speaker = OWNER_ROLE if event.get("speaker_is_owner") is True else "other"
        elif speaker == "auto":
            speaker = resolve_speaker(Path(args.db), quote, event.get("at"))
        depth = compute_depth(record)
        record["depth"] = depth
        if speaker != OWNER_ROLE:
            # 只有主人的指出才允许推进；其他人指出只记录（防误触发/钓鱼）。
            record_observation(record, depth, event, quote, speaker, now, "非主人指出，只记录")
            applied += 1
            print(f"  · {record['id']} 非主人指出（{speaker}），只记录不注入")
            continue
        if depth["grade"] == "deep" and advanced_deep:
            # 不自动排序：同一轮只推进第一条 deep，其余保持 sealed，由人用 list 决定。
            record_observation(
                record, depth, event, quote, speaker, now, "本轮已推进一条 deep，其余保持 sealed"
            )
            applied += 1
            print(f"  · {record['id']} 本轮已有 deep 推进，保持 sealed（不自动排序）")
            continue
        if depth["grade"] != "deep":
            trigger = record.setdefault("trigger", {})
            trigger.setdefault("observations", [])
            trigger["observations"].append(
                {
                    "evt_id": event["id"],
                    "quote": quote,
                    "by": speaker,
                    "at": iso(now),
                    "reason": str(hit.get("reason") or ""),
                    "depth": depth,
                }
            )
            trigger["observations"] = trigger["observations"][-10:]
            record["updated_at"] = iso(now)
            applied += 1
            print(
                f"  · {record['id']} provisional"
                f"（{depth['span_days']} 天 / {depth['events']} 事件 / "
                f"{depth['scenes']} 场景），只记录不注入"
            )
            continue
        apply_trigger(record, event, quote, speaker, now, "fixture" if args.llm_fixture else "llm")
        record["trigger"]["reason"] = str(hit.get("reason") or "")
        advanced_deep = True
        applied += 1
        print(f"  ✓ {record['id']} → surfaced（{speaker}）：{truncate(quote, 60)}")

    if args.dry_run:
        print("\n[dry-run] 未写盘。")
        return 0
    if applied:
        atomic_write_jsonl(Path(args.implicit), records)
        print(f"\n已写入：{args.implicit}")
    return 0


WATCH_STATE_NAME = "implicit_watch_state.json"
PENDING_NAME = "pending_awakening.json"
PENDING_TTL_MINUTES = 30
PENDING_MAX_AGE_MINUTES = 10  # 断线补扫到的小时前旧事件，不得说成「刚才」
BEHAVIOR_FREEZE_NAME = "implicit_behavior_frozen"  # 存在即冻结行为层（不新增派生经验）


def to_second_person(text: str) -> str:
    """把派生的第一人称倾向句转成第二人称提示语；只处理句首，不全局替换。"""
    text = (text or "").strip()
    for src, dst in (
        ("我倾向", "你倾向"),
        ("我会", "你会"),
        ("我不太", "你不太"),
        ("我不", "你不"),
    ):
        if text.startswith(src):
            return dst + text[len(src) :]
    return text


def record_observation(
    record: dict,
    depth: dict,
    event: dict,
    quote: str,
    speaker: str,
    now: datetime,
    reason: str,
) -> None:
    """只记录、不注入：provisional / 非主人 / 陈旧事件都走这里。"""
    trigger = record.setdefault("trigger", {})
    trigger.setdefault("observations", [])
    trigger["observations"].append(
        {
            "evt_id": event.get("id"),
            "quote": quote,
            "by": speaker,
            "at": iso(now),
            "reason": reason,
            "depth": depth,
        }
    )
    trigger["observations"] = trigger["observations"][-10:]
    record["depth"] = depth
    record["updated_at"] = iso(now)


def write_pending(
    implicit_path: Path,
    record: dict,
    event: dict,
    quote: str,
    speaker: str,
    now: datetime,
    records: list[dict],
) -> Path | None:
    """写一次性「被说破」提示给 replyer。

    两道保护：已有未过期提示不覆盖；全局 7 天内已有别的承认注入则不再写。
    """
    path = implicit_path.parent / PENDING_NAME
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        existing = None
    if isinstance(existing, dict) and not existing.get("consumed_at"):
        expire = parse_time(existing.get("expires_at"))
        if expire is not None and expire > now:
            return None
    for other in records:
        if other is record:
            continue
        trigger = other.get("trigger") or {}
        if trigger.get("status") != "detected" or not trigger.get("at"):
            continue
        when = parse_time(trigger.get("at"))
        if when is not None and (now - when) <= timedelta(days=GLOBAL_AWAKEN_COOLDOWN_DAYS):
            return None
    payload = {
        "implicit_id": record["id"],
        "evt_id": event["id"],
        "quote": quote,
        "pattern": record.get("pattern"),
        "behavior": to_second_person((record.get("derived") or {}).get("tendency") or ""),
        "by": speaker,
        # 会话锚定：D 只允许在同一个群/会话的下一轮消费，防跨群串台
        "room": event.get("context"),
        "scene": event.get("scene"),
        "session": (event.get("evidence") or {}).get("session"),
        "created_at": iso(now),
        "expires_at": iso(now + timedelta(minutes=PENDING_TTL_MINUTES)),
        "consumed_at": None,
    }
    atomic_write_json(path, payload)
    return path


def run_watch(args) -> int:
    """C 极简：增量扫事件 → 判定被说破 → 更新档案 + 写 pending。由计划任务每 2 分钟跑。"""
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    # 稳定系统：一次只处理一个模式；承认后 14 天观察期内不再检测新说破。
    for record in records:
        status = record.get("status")
        if status == "surfaced":
            print(f"已有 surfaced 条目 {record['id']}，先处理（awaken / integrate），本轮不检测新说破。")
            return 0
        if status == "awakened":
            at = parse_time((record.get("awakening") or {}).get("at"))
            if at is not None and (now - at) < timedelta(days=14):
                print(f"承认观察期内（{record['id']}），本轮不检测新说破。")
                return 0

    sealed = [record for record in records if record.get("status") == "sealed"]
    if not sealed:
        print("没有 sealed 状态的内隐条目，watch 跳过。")
        return 0

    implicit_path = Path(args.implicit)
    state_path = implicit_path.parent / WATCH_STATE_NAME
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    last_at = parse_time(state.get("last_event_at"))
    cutoff = (last_at - timedelta(minutes=2)) if last_at else (now - timedelta(minutes=10))
    events = load_events(Path(args.events), cutoff, max(args.max_events, 50))
    if last_at is not None:
        events = [event for event in events if (parse_time(event.get("at")) or now) > last_at]
    if not events:
        print("没有新事件。")
        if not args.dry_run:
            atomic_write_json(
                state_path, {**state, "last_event_at": iso(now), "updated_at": iso(now)}
            )
        return 0

    hits, messages = judge_triggers(
        sealed, events, Path(args.llm_fixture) if args.llm_fixture else None
    )
    print(f"新事件 {len(events)} 条；预筛 {len(messages)} 条；命中 {len(hits)} 条")
    events_by_id = {str(event["id"]): event for event in events}
    records_by_id = {record["id"]: record for record in records}
    applied = 0
    advanced_deep = False
    for hit in hits[:5]:
        if not isinstance(hit, dict):
            continue
        record = records_by_id.get(str(hit.get("implicit_id")))
        event = events_by_id.get(str(hit.get("evt_id")))
        quote = str(hit.get("quote") or "").strip()
        if record is None or record.get("status") != "sealed" or event is None:
            continue
        if not _valid_quote(quote, event):
            print(f"  ✗ 非逐字 quote，跳过：{quote!r}")
            continue
        current = parse_time((record.get("trigger") or {}).get("cooldown_until"))
        if current is not None and current > now:
            print(f"  ✗ 跳过 {record['id']}：冷却中（到 {iso(current)}）")
            continue
        speaker = args.trigger_by
        if speaker == "event":
            # 只用事件里已验证的发言者；缺失/未核实一律按其他人处理（保守，不默认主人）。
            speaker = OWNER_ROLE if event.get("speaker_is_owner") is True else "other"
        elif speaker == "auto":
            speaker = resolve_speaker(Path(args.db), quote, event.get("at"))
        depth = compute_depth(record)
        event_at = parse_time(event.get("at"))
        # 稳定系统：只有主人的指出才允许注入；其他人指出只记录，防钓鱼/群聊误触发。
        if speaker != OWNER_ROLE:
            record_observation(
                record, depth, event, quote, speaker, now, "非主人指出，只记录"
            )
            applied += 1
            print(f"  · {record['id']} 非主人指出（{speaker}），只记录不注入")
            continue
        # 断线补扫：旧事件不得说成「刚才」。
        if event_at is None or (now - event_at) > timedelta(minutes=PENDING_MAX_AGE_MINUTES):
            record_observation(
                record, depth, event, quote, speaker, now, "陈旧事件，只记录"
            )
            applied += 1
            print(f"  · {record['id']} 陈旧事件（{event.get('at')}），只记录不注入")
            continue
        if depth["grade"] != "deep":
            # 只有深刻、跨时间、跨场景的模式才允许注入。
            record_observation(record, depth, event, quote, speaker, now, "provisional")
            applied += 1
            print(
                f"  · {record['id']} provisional"
                f"（{depth['span_days']} 天 / {depth['events']} 事件 / "
                f"{depth['scenes']} 场景），只记录不注入"
            )
            continue
        if advanced_deep:
            # 不自动排序：同一轮只推进第一条 deep，其余保持 sealed。
            record_observation(
                record, depth, event, quote, speaker, now, "本轮已推进一条 deep，其余保持 sealed"
            )
            applied += 1
            print(f"  · {record['id']} 本轮已有 deep 推进，保持 sealed（不自动排序）")
            continue
        apply_trigger(
            record, event, quote, speaker, now, "fixture" if args.llm_fixture else "llm"
        )
        advanced_deep = True
        record["trigger"]["reason"] = str(hit.get("reason") or "")
        path = write_pending(implicit_path, record, event, quote, speaker, now, records)
        applied += 1
        print(
            f"  ✓ {record['id']} → surfaced（{speaker}）；"
            f"pending={'已写 ' + str(path) if path else '未写（已有提示或全局冷却）'}"
        )

    if args.dry_run:
        print("\n[dry-run] 未写盘。")
        return 0
    if applied:
        atomic_write_jsonl(implicit_path, records)
    new_last = max((parse_time(event.get("at")) or now) for event in events)
    atomic_write_json(
        state_path, {"last_event_at": iso(new_last), "updated_at": iso(now)}
    )
    print(f"已推进 watch 状态到 {iso(new_last)}")
    return 0


def resolve_speaker(db_path: Path, quote: str, at: Any) -> str:
    """尝试把触发原话对回主人的一条消息；对不上就按 other 处理（保守）。"""
    if not db_path.is_file() or not quote:
        return "other"
    when = parse_time(str(at)) if at else None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            if when is not None:
                start = (when - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
                end = (when + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
                rows = con.execute(
                    "SELECT user_id FROM mai_messages "
                    "WHERE processed_plain_text LIKE ? AND timestamp BETWEEN ? AND ? "
                    "LIMIT 5",
                    (f"%{quote}%", start, end),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT user_id FROM mai_messages "
                    "WHERE processed_plain_text LIKE ? LIMIT 5",
                    (f"%{quote}%",),
                ).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return "other"
    for (user_id,) in rows:
        if str(user_id) == OWNER_ID:
            return OWNER_ROLE
    return "other"


# ---------------------------------------------------------------- awaken


AWAKEN_PROMPT = """你在帮一个角色对「被说破的模式」做一句承认。只生成一句，不解释原因。

模式：{pattern}
被人这样指出：{quote}
当时场景：{scene} / {context}
证据（角色的真实动作）：{evidence}

规则：
1. 第一人称、一行、≤120 字，像当场接话，不要书面总结。
2. 只承认「我确实会…」这个可观察的行为；禁止解释为什么（因为/所以/内心/渴望/害怕/阴影/潜意识…）。
3. 不写「我学到了/我明白了/我悟了」这类空话。
4. 可以带一点角色平时的语气，但不要演成剧本。
5. 不要提这是文件/设定/模型。

输出 JSON：{{"awakening": {{"text": "承认句"}}}}
"""


def _awakening_is_clean(text: str, record: dict) -> tuple[bool, str]:
    if not text or "\n" in text or "\r" in text:
        return False, "承认句为空或含换行"
    if len(text) > 120:
        return False, "承认句超过 120 字"
    for word in EXPLAIN_WORDS:
        if word in text:
            return False, f"承认句含解释词「{word}」（只准承认行为，不准解释）"
    for phrase in AWAKENING_EMPTY_PHRASES:
        if phrase in text:
            return False, f"承认句含空话「{phrase}」"
    hypothesis = str(record.get("hypothesis_speculative") or "")
    if hypothesis and not _no_ngram_leak(hypothesis, text):
        return False, "承认句泄漏了内隐推测的连续片段"
    conditioning = record.get("conditioning") or {}
    for label, source in (
        ("conditioning.quote", conditioning.get("quote")),
        ("similarity_basis", record.get("similarity_basis")),
    ):
        source_text = str(source or "").strip()
        if source_text and not _no_ngram_leak(source_text, text):
            return False, f"承认句泄漏了 {label} 的连续片段（只准承认行为，不准提来源）"
    pattern = str(record.get("pattern") or "")
    overlap = char_bigrams(text) & char_bigrams(pattern)
    if len(overlap) < 2:
        return False, "承认句与模式几乎没有行为上的重合"
    return True, ""


def load_proposal_store(plugin_dir: Path, filename: str | None = None):
    """按文件路径隔离加载提案链，避免不同插件的同名 proposal_store 串台。"""
    plugin_dir = Path(plugin_dir).resolve()
    name = filename or os.environ.get("IMPLICIT_PROPOSAL_STORE") or "proposal_store.py"
    path = plugin_dir / name
    if not path.is_file():
        return None
    module_name = "implicit_proposal_store_" + hashlib.sha256(
        str(path).encode("utf-8")
    ).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def persona_id_from_config(plugin_dir: Path) -> str:
    cfg = plugin_dir / "config.toml"
    if not cfg.is_file():
        return "default"
    try:
        return str(load_toml(cfg).get("persona", {}).get("persona_id") or "default")
    except Exception:  # noqa: BLE001
        return "default"


def find_owner_message(db_path: Path, quote: str, at: Any) -> dict | None:
    """把触发原话对回主人的一条真实消息，供提案逐字校验。"""
    if not db_path.is_file() or not quote:
        return None
    when = parse_time(str(at)) if at else None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            params: list[Any] = [OWNER_ID]
            sql = (
                "SELECT message_id, timestamp, session_id, processed_plain_text "
                "FROM mai_messages WHERE user_id = ? AND processed_plain_text LIKE ?"
            )
            params.append(f"%{quote}%")
            if when is not None:
                sql += " AND timestamp BETWEEN ? AND ?"
                params.extend(
                    [
                        (when - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
                        (when + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
                    ]
                )
            sql += " ORDER BY id DESC LIMIT 5"
            rows = con.execute(sql, params).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if len(rows) != 1:
        return None
    message_id, timestamp, session_id, text = rows[0]
    if quote not in str(text or ""):
        return None
    return {
        "message_id": str(message_id),
        "timestamp": str(timestamp or ""),
        "session_id": str(session_id or ""),
        "text": str(text or ""),
    }


def run_awaken(args) -> int:
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    surfaced = [
        record
        for record in records
        if record.get("status") == "surfaced"
        and (record.get("trigger") or {}).get("status") == "detected"
    ]
    if not surfaced:
        print("没有 surfaced 状态的内隐条目，无需觉察。")
        return 0

    proposal_store = load_proposal_store(Path(args.plugin_dir), getattr(args, "proposal_store_file", None) or None)
    runtime_draft = (
        Path(args.plugin_data) / "personas" / args.persona / "IDENTITY.MD"
        if args.persona
        else Path(args.plugin_data) / "personas" / persona_id_from_config(Path(args.plugin_dir)) / "IDENTITY.MD"
    )
    persona = args.persona or persona_id_from_config(Path(args.plugin_dir))

    applied = 0
    for record in surfaced:
        trigger = record.get("trigger") or {}
        quote = str(trigger.get("quote") or "")
        by = str(trigger.get("by") or "other")
        depth = compute_depth(record)
        record["depth"] = depth
        print(f"\n—— {record['id']} ——")
        print(f"模式：{record['pattern']}")
        print(f"被指出：{quote}（by={by}）")
        if depth["grade"] != "deep":
            print(
                f"  ✗ provisional（{depth['span_days']} 天 / {depth['events']} 事件 / "
                f"{depth['scenes']} 场景），不生成承认；先继续积累真实证据。"
            )
            continue

        if by != OWNER_ROLE:
            # 非主人的指出：只生成承认候选，不自动进叙事提案（提案的 quote 必须是主人原话）。
            text = _ask_awakening(record, quote, args)
            if not text:
                continue
            ok, reason = _awakening_is_clean(text, record)
            if not ok:
                print(f"  ✗ 承认候选被拒：{reason}")
                continue
            record["awakening"] = {
                "text": text,
                "proposal_id": None,
                "at": iso(now),
                "quote": quote,
                "quote_message_id": None,
                "note": "非主人指出，等主人决定是否转叙事提案",
            }
            record["status"] = "awakened"
            record["updated_at"] = iso(now)
            applied += 1
            print(f"  ✓ 承认候选（未生成提案）：{text}")
            continue

        resolver = getattr(args, "owner_message_resolver", None)
        if callable(resolver):
            try:
                owner_msg = resolver(quote, trigger.get("at"))
            except Exception:  # noqa: BLE001
                owner_msg = None
        else:
            owner_msg = find_owner_message(Path(args.db), quote, trigger.get("at"))
        if owner_msg is None:
            if args.llm_fixture:
                owner_msg = {
                    "message_id": f"fixture_{sha256_text(quote)[:8]}",
                    "timestamp": trigger.get("at"),
                    "session_id": "fixture",
                    "text": quote,
                }
                print("  [fixture] 使用合成 message_id 继续（仅演示）")
            else:
                print("  ✗ 找不到能逐字对上的主人消息，跳过（不生成提案）")
                continue

        text = _ask_awakening(record, quote, args)
        if not text:
            continue
        ok, reason = _awakening_is_clean(text, record)
        if not ok:
            print(f"  ✗ 承认句被拒：{reason}")
            continue

        if proposal_store is None:
            print("  ✗ 找不到运行时 proposal_store.py，无法构造提案")
            continue
        if not runtime_draft.is_file():
            print(f"  ✗ 运行时叙事草稿不存在：{runtime_draft}")
            continue
        evidence = [trigger["evt_id"]]
        for item in record.get("source_events", []):
            if item["id"] not in evidence:
                evidence.append(item["id"])
            if len(evidence) >= 3:
                break
        try:
            proposal = proposal_store.build_proposal(
                persona_id=persona,
                kind="IDENTITY",
                perspective="first",
                append_line=text,
                quote=quote,
                quote_source={
                    "session": owner_msg["session_id"],
                    "message_id": owner_msg["message_id"],
                    "at": owner_msg.get("timestamp"),
                },
                evidence=evidence,
                file_sha256_before=proposal_store.sha256_file(runtime_draft),
                rationale="内隐条目被主人说破后生成的承认句（implicit_layer.awaken）",
            )
        except Exception as exc:  # noqa: BLE001
            print(f"  ✗ 提案构造失败：{exc}")
            continue

        record["awakening"] = {
            "text": text,
            "proposal_id": proposal["proposal_id"],
            "at": iso(now),
            "quote": quote,
            "quote_message_id": owner_msg["message_id"],
            "note": None,
        }
        record["status"] = "awakened"
        record["updated_at"] = iso(now)
        record.setdefault("revisions", []).append(
            {
                "at": iso(now),
                "by": "system",
                "reason": f"生成承认句与提案 {proposal['proposal_id']}",
            }
        )
        applied += 1
        print(f"  ✓ 承认句：{text}")
        if args.dry_run:
            print(f"  [dry-run] 未写提案 {proposal['proposal_id']}")
        else:
            path = proposal_store.write_proposal(
                Path(args.proposal_data_dir), persona, proposal
            )
            print(f"  ✓ 提案已写入：{path}")
            print(f"  批准：/laputa approve {proposal['proposal_id']}")

    if args.dry_run:
        print("\n[dry-run] 未写盘。")
        return 0
    if applied:
        atomic_write_jsonl(Path(args.implicit), records)
        print(f"\n已写入：{args.implicit}")
    return 0


def _ask_awakening(record: dict, quote: str, args) -> str:
    trigger = record.get("trigger") or {}
    # EC 的 conditioning 原文与 similarity_basis 不进觉察提示：只给行为证据，不给来源。
    visible_events = [
        item for item in record.get("source_events", []) if item.get("role") != "conditioning"
    ] or record.get("source_events", [])
    evidence = "；".join(
        truncate(item.get("quote"), 80) for item in visible_events[:3]
    )
    prompt = AWAKEN_PROMPT.format(
        pattern=record["pattern"],
        quote=quote,
        scene=(record.get("pattern_tags") or {}).get("scene", ""),
        context=(record.get("pattern_tags") or {}).get("room", ""),
        evidence=evidence,
    )
    try:
        raw = call_llm(
            prompt, fixture=Path(args.llm_fixture) if args.llm_fixture else None, temperature=0.5
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  ✗ 觉察生成失败：{exc}")
        return ""
    if isinstance(raw, dict) and "awakening" in raw:
        raw = raw["awakening"]
    text = str(raw.get("text") or "").strip() if isinstance(raw, dict) else ""
    return text


# ---------------------------------------------------------------- integrate


def run_integrate(args) -> int:
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    target = None
    for record in records:
        awakening = record.get("awakening") or {}
        if awakening.get("proposal_id") == args.proposal_id:
            target = record
            break
    if target is None:
        raise Fatal(f"没有内隐条目关联提案 {args.proposal_id}")

    proposal_store = load_proposal_store(Path(args.plugin_dir), getattr(args, "proposal_store_file", None) or None)
    if proposal_store is None:
        raise Fatal("找不到运行时 proposal_store.py")
    persona = args.persona or persona_id_from_config(Path(args.plugin_dir))
    _, proposal = proposal_store.find_proposal(
        Path(args.proposal_data_dir), persona, args.proposal_id
    )
    if proposal.get("status") != "approved" or not proposal.get("applied_revision"):
        raise Fatal(
            f"提案状态是 {proposal.get('status')}，尚未批准；批准后才能标记 integrated"
        )
    target["status"] = "integrated"
    target["integration"] = {
        "proposal_id": args.proposal_id,
        "kind": proposal.get("kind"),
        "revision": proposal.get("applied_revision"),
        "approved_by": proposal.get("reviewed_by"),
        "at": iso(now),
    }
    target["updated_at"] = iso(now)
    target.setdefault("revisions", []).append(
        {
            "at": iso(now),
            "by": "system",
            "reason": f"提案 {args.proposal_id} 已批准，内隐条目和解（integrated）",
        }
    )
    atomic_write_jsonl(Path(args.implicit), records)
    print(f"✓ {target['id']} → integrated（revision {proposal.get('applied_revision')}）")
    return 0


# ---------------------------------------------------------------- EC 人工闸门


def _find_record(records: list[dict], implicit_id: str) -> dict | None:
    return next((record for record in records if record.get("id") == implicit_id), None)


def _require_owner(args) -> str | None:
    """人工闸门：只有主人角色 + 显式 --yes 才能写确认。"""
    operator = str(getattr(args, "operator", "") or "").strip()
    if operator != OWNER_ROLE:
        print(f"  ✗ 拒绝：操作者必须是主人（{OWNER_ROLE}），收到 {operator!r}")
        return None
    if not getattr(args, "yes", False):
        print("  ✗ 拒绝：这是人工确认命令，必须显式加 --yes")
        return None
    return operator


def run_confirm(args) -> int:
    """人工确认 EC 的 conditioning（结构满足 ≠ 模式成立）。只改 depth/确认，不改 status。"""
    operator = _require_owner(args)
    if operator is None:
        return 2
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    record = _find_record(records, args.implicit_id)
    if record is None:
        raise Fatal(f"找不到内隐条目 {args.implicit_id}")
    if (record.get("pattern_type") or "habit") != "emotional_conditioning":
        print("  ✗ 拒绝：只有 emotional_conditioning 条目需要人工确认")
        return 2
    problems = _ec_structure_problems(record)
    if problems:
        same_context = [p for p in problems if "同会话且不足 1 小时" in p]
        if not (args.override_same_context and same_context and problems == same_context):
            print(f"  ✗ 结构判据未过：{problems[0]}")
            return 2
        if not str(args.reason or "").strip():
            print("  ✗ 覆盖同会话限制时必须写 --reason")
            return 2
    conditioning = record.setdefault("conditioning", {})
    conditioning["confirmed_by"] = operator
    conditioning["confirmed_at"] = iso(now)
    conditioning["reason"] = str(args.reason or "")
    record["depth"] = compute_depth(record)
    record["updated_at"] = iso(now)
    record.setdefault("revisions", []).append(
        {
            "at": iso(now),
            "by": operator,
            "reason": f"人工确认 EC conditioning{('（覆盖同会话限制：' + args.reason + '）') if args.override_same_context else ''}",
        }
    )
    if not args.dry_run:
        atomic_write_jsonl(Path(args.implicit), records)
    print(f"✓ {record['id']} confirmed_by={operator}；depth={record['depth']}")
    return 0


def run_unconfirm(args) -> int:
    operator = _require_owner(args)
    if operator is None:
        return 2
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    record = _find_record(records, args.implicit_id)
    if record is None:
        raise Fatal(f"找不到内隐条目 {args.implicit_id}")
    conditioning = record.setdefault("conditioning", {})
    conditioning["confirmed_by"] = None
    conditioning["confirmed_at"] = None
    conditioning["reason"] = str(args.reason or "")
    record["depth"] = compute_depth(record)
    record["updated_at"] = iso(now)
    record.setdefault("revisions", []).append(
        {"at": iso(now), "by": operator, "reason": f"撤销人工确认：{args.reason}"}
    )
    if not args.dry_run:
        atomic_write_jsonl(Path(args.implicit), records)
    print(f"✓ {record['id']} 已撤销确认；depth={record['depth']}")
    return 0


def run_relabel(args) -> int:
    """改模式类型（不改 id）。EC → habit 清确认；habit → EC 必须重新过结构判据。"""
    operator = _require_owner(args)
    if operator is None:
        return 2
    target = args.to
    if target not in PATTERN_TYPES:
        raise Fatal(f"未知 pattern_type：{target}")
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    record = _find_record(records, args.implicit_id)
    if record is None:
        raise Fatal(f"找不到内隐条目 {args.implicit_id}")
    current = record.get("pattern_type") or "habit"
    if current == target:
        print(f"  · {record['id']} 已经是 {target}，无需改")
        return 0
    if target == "emotional_conditioning":
        record["pattern_type"] = target
        problems = _ec_structure_problems(record)
        if problems:
            record["pattern_type"] = current  # 不写盘
            print(f"  ✗ 结构判据未过，拒绝 relabel：{problems[0]}")
            return 2
        record.setdefault("conditioning", {})["confirmed_by"] = None
        record["conditioning"]["confirmed_at"] = None
    else:
        record["pattern_type"] = "habit"
        conditioning = record.setdefault("conditioning", {})
        conditioning["confirmed_by"] = None
        conditioning["confirmed_at"] = None
    record["depth"] = compute_depth(record)
    record["updated_at"] = iso(now)
    record.setdefault("revisions", []).append(
        {
            "at": iso(now),
            "by": operator,
            "reason": f"relabel {current} → {target}：{args.reason}",
        }
    )
    if not args.dry_run:
        atomic_write_jsonl(Path(args.implicit), records)
    print(f"✓ {record['id']} relabel {current} → {target}；depth={record['depth']}")
    return 0


# ---------------------------------------------------------------- 阻力与回滚

RESIST_TYPES = ("R1", "R2", "R3", "R4", "R5")


def run_resist(args) -> int:
    """人工记录承认阻力：R1 辩解 / R2 转移 / R3 沉默 / R4 拒绝 / R5 部分承认。"""
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    target = next((record for record in records if record["id"] == args.implicit_id), None)
    if target is None:
        raise Fatal(f"找不到内隐条目：{args.implicit_id}")
    rtype = args.type.upper()
    if rtype not in RESIST_TYPES:
        raise Fatal(f"阻力类型必须是 {'/'.join(RESIST_TYPES)}")
    target.setdefault("resistance", []).append(
        {"type": rtype, "quote": args.quote, "at": iso(now), "note": args.note}
    )
    target["resistance"] = target["resistance"][-20:]
    if rtype == "R4":
        target["status"] = "retired"
        target["retired_reason"] = "R4 拒绝：该条目永久停止"
    target["updated_at"] = iso(now)
    target.setdefault("revisions", []).append(
        {"at": iso(now), "by": OWNER_ROLE, "reason": f"承认阻力 {rtype}"}
    )
    atomic_write_jsonl(Path(args.implicit), records)
    print(
        f"✓ {target['id']} 记录 {rtype}"
        + ("，条目转为 retired（永久停止）" if rtype == "R4" else "")
    )
    return 0


def run_rollback(args) -> int:
    """承认后回滚：退回 sealed，承认句标 rolled_back，单条冷却 30 天。"""
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    target = next((record for record in records if record["id"] == args.implicit_id), None)
    if target is None:
        raise Fatal(f"找不到内隐条目：{args.implicit_id}")
    if target.get("status") not in ("surfaced", "awakened", "integrated"):
        raise Fatal(f"当前状态 {target.get('status')} 不可回滚")
    target["status"] = "sealed"
    trigger = target.setdefault("trigger", {})
    trigger["status"] = "rolled_back"
    trigger["cooldown_until"] = iso(now + timedelta(days=30))
    if isinstance(target.get("awakening"), dict):
        target["awakening"]["rolled_back_at"] = iso(now)
        target["awakening"]["rolled_back_reason"] = args.reason
    if isinstance(target.get("integration"), dict):
        target["integration"]["rolled_back_at"] = iso(now)
    target["updated_at"] = iso(now)
    target.setdefault("revisions", []).append(
        {"at": iso(now), "by": OWNER_ROLE, "reason": f"回滚：{args.reason}"}
    )
    atomic_write_jsonl(Path(args.implicit), records)
    print(f"✓ {target['id']} → sealed（30 天冷却，历史保留）")
    return 0


def run_backfill(args) -> int:
    """回填旧条目的 scene/context/depth/style_hint（幂等；不改变状态）。"""
    now = parse_time(args.now) or now_local()
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    if not records:
        print("内隐档案为空。")
        return 0
    events = load_events(Path(args.events), None, 10000)
    by_id = {str(event["id"]): event for event in events}
    changed = 0
    for record in records:
        before = json.dumps(record, sort_keys=True, ensure_ascii=False)
        for item in record.get("source_events") or []:
            event = by_id.get(str(item.get("id")))
            if event is None:
                continue
            if not item.get("scene") and event.get("scene"):
                item["scene"] = event.get("scene")
            if not item.get("context") and event.get("context"):
                item["context"] = event.get("context")
        record.setdefault("pattern_type", "habit")
        record["depth"] = compute_depth(record)
        record.setdefault("style_hint", [])
        if json.dumps(record, sort_keys=True, ensure_ascii=False) != before:
            record["updated_at"] = iso(now)
            changed += 1
    for record in records:
        print(f"{record['id']} [{record['status']}] depth={record.get('depth')}")
    if args.dry_run:
        print(f"\n[dry-run] {changed} 条会更新，未写盘。")
        return 0
    atomic_write_jsonl(Path(args.implicit), records)
    print(f"\n已回填 {changed} 条：{args.implicit}")
    return 0


# ---------------------------------------------------------------- list


def run_list(args) -> int:
    records, errors = load_implicit(Path(args.implicit))
    for error in errors:
        print(f"[warn] 已有档案：{error}")
    if not records:
        print("内隐档案为空。")
        return 0
    for record in records:
        trigger = record.get("trigger") or {}
        awakening = record.get("awakening") or {}
        print(
            f"{record['id']} [{record['status']}] {truncate(record.get('pattern'), 80)}"
        )
        print(f"    派生：{truncate((record.get('derived') or {}).get('tendency'), 80)}")
        if trigger.get("quote"):
            print(f"    被说破：{truncate(trigger['quote'], 60)}（{trigger.get('by')}）")
        if awakening.get("proposal_id"):
            print(f"    提案：{awakening['proposal_id']}")
    return 0


# ---------------------------------------------------------------- 自检


def _fixture_events() -> list[dict]:
    base = {
        "schema_version": 1,
        "scene": "group",
        "context": "demo-room-alpha",
        "participants": ["群友A", "群友B"],
        "planner": {"tool_calls": ["reply"]},
        "reply": {"sent": True},
    }

    def event(index: int, happened: str, action: str, context: str = "demo-room-alpha") -> dict:
        # 时间跨 20 天、后三条换群：让 fixture 满足「深刻」门槛（≥14 天、≥2 会话）。
        days = {1: 15, 2: 19, 3: 23, 4: 27, 5: 1, 6: 5}
        month = {1: 11, 2: 11, 3: 11, 4: 11, 5: 12, 6: 12}
        return {
            **base,
            "context": context,
            "id": f"evt_test_{index:02d}",
            "at": f"2026-{month[index]:02d}-{days[index]:02d}T12:{index:02d}:00+08:00",
            "happened": happened,
            "my_action": action,
        }

    return [
        event(1, "群友A：这次延迟总不能怪我们吧", "回复：这锅我可不背，参数是你自己改的"),
        event(2, "群友B：你每次都把问题绕回我们身上", "回复：不是我绕，是你们自己接的"),
        event(3, "群友A：又往我们身上推了", "回复：我只是把责任放回它该在的地方"),
        event(4, "群友C：今天天气不错", "回复：适合窝着看老片子", context="demo-room-beta"),
        event(5, "群友D：这锅算谁的", "回复：谁先提的算谁的，反正不是我", context="demo-room-beta"),
        event(6, "群友B：你就会把问题推回来", "回复：这叫有来有回", context="demo-room-beta"),
    ]


def _self_test() -> int:
    passed = 0
    failed = 0
    skipped = 0

    def check(name: str, condition: bool, detail: str = "") -> None:
        nonlocal passed, failed
        if condition:
            passed += 1
            print(f"  PASS {name}")
        else:
            failed += 1
            print(f"  FAIL {name} {detail}")

    print("== 内隐层自检 ==")
    events = _fixture_events()
    events_by_id = {event["id"]: event for event in events}

    raw_candidate = {
        "pattern": "在群里被指出把话题或责任推回去时，我倾向用一句俏皮话把话头丢回给对方，而不解释",
        "pattern_tags": {"scene": "group", "room": "demo-room-alpha", "topic": "被调侃"},
        "hypothesis_speculative": "可能与不想在玩笑里落于下风有关",
        "style_hint": ["response_inhibition"],
        "cues": ["甩锅", "你每次都", "又来了"],
        "derived_experience": {
            "situation": "在群里被人拿话头打趣时",
            "tendency": "我倾向用俏皮话把话头丢回去，不认真解释",
        },
        "evidence": [
            {"id": "evt_test_01", "quote": "这锅我可不背"},
            {"id": "evt_test_02", "quote": "你每次都把问题绕回我们身上"},
            {"id": "evt_test_03", "quote": "又往我们身上推了"},
            {"id": "evt_test_05", "quote": "这锅算谁的"},
        ],
    }

    cleaned, warnings, reason = validate_candidate(raw_candidate, events_by_id, [])
    check("合法候选通过", cleaned is not None and not reason, reason)
    check(
        "内隐推测不泄漏进派生句",
        cleaned is not None
        and _no_ngram_leak(cleaned["hypothesis_speculative"], cleaned["derived"]["tendency"]),
    )

    bad = dict(raw_candidate)
    bad["pattern"] = "我是个爱甩锅的人"
    _, _, reason = validate_candidate(bad, events_by_id, [])
    check("全局属性句被拒", reason != "", reason)

    bad = dict(raw_candidate)
    bad["evidence"] = [
        {"id": "evt_test_01", "quote": "编造的引用"},
        {"id": "evt_test_02", "quote": "你每次都把问题绕回我们身上"},
        {"id": "evt_test_03", "quote": "又往我们身上推了"},
    ]
    _, _, reason = validate_candidate(bad, events_by_id, [])
    check("篡改 quote 被拒", "逐字" in reason, reason)

    bad = dict(raw_candidate)
    bad["evidence"] = [
        {"id": "evt_test_01", "quote": "这锅我可不背"},
        {"id": "evt_test_02", "quote": "你每次都把问题绕回我们身上"},
    ]
    _, _, reason = validate_candidate(bad, events_by_id, [])
    check("证据不足被拒", "不足" in reason, reason)

    bad = dict(raw_candidate)
    bad["derived_experience"] = {
        "situation": "在群里被人打趣时",
        "tendency": "我总把话头丢回去，因为我不想输",
    }
    _, _, reason = validate_candidate(bad, events_by_id, [])
    check("派生句含解释词被拒", "解释词" in reason, reason)

    bad = dict(raw_candidate)
    bad["hypothesis_speculative"] = "她内心渴望被关注"
    cleaned_h, warns_h, _ = validate_candidate(bad, events_by_id, [])
    check(
        "推测含心理词被丢弃但条目保留",
        cleaned_h is not None and cleaned_h["hypothesis_speculative"] is None and any("丢弃" in w for w in warns_h),
    )

    # build 全链路（fixture）
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        out = tmp_path / "implicit_sealed.jsonl"
        knowledge = tmp_path / "self_knowledge.jsonl"
        fixture = tmp_path / "build_fixture.json"
        fixture.write_text(
            json.dumps({"implicits": [raw_candidate]}, ensure_ascii=False), encoding="utf-8"
        )
        args = argparse.Namespace(
            events=str(tmp_path / "events.jsonl"),
            knowledge=str(knowledge),
            out=str(out),
            days=30,
            max_events=100,
            llm_fixture=str(fixture),
            emit_experience=True,
            dry_run=False,
            now="2026-12-08T12:00:00+08:00",
        )
        atomic_write_jsonl(tmp_path / "events.jsonl", events)
        rc = run_build(args)
        check("build 退出码 0", rc == 0, str(rc))
        records, _ = load_implicit(out)
        check("build 写入 1 条 sealed", len(records) == 1 and records[0]["status"] == "sealed")
        check(
            "假设标注 never_injected",
            records and records[0].get("hypothesis_policy") == "never_injected",
        )
        check(
            "style_hint 按枚举存储",
            records and records[0].get("style_hint") == ["response_inhibition"],
        )
        check(
            "跨 14 天/跨群的 fixture 被判 deep",
            records and records[0].get("depth", {}).get("grade") == "deep",
            str(records[0].get("depth") if records else None),
        )
        check("派生经验已写经验库", knowledge.is_file() and len(load_knowledge(knowledge)) == 1)
        exp = load_knowledge(knowledge)[0] if knowledge.is_file() else {}
        check(
            "经验库不含内隐推测原文",
            bool(exp)
            and _no_ngram_leak(
                records[0]["hypothesis_speculative"],
                json.dumps(exp, ensure_ascii=False),
            ),
        )
        check("派生经验 evidence ≥2", exp and len(exp.get("evidence") or []) >= 2)

        # detect（fixture）
        detect_fixture = tmp_path / "detect_fixture.json"
        detect_fixture.write_text(
            json.dumps(
                {
                    "hits": [
                        {
                            "implicit_id": records[0]["id"],
                            "evt_id": "evt_test_02",
                            "quote": "你每次都把问题绕回我们身上",
                            "reason": "直接指出了模式",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        detect_args = argparse.Namespace(
            events=str(tmp_path / "events.jsonl"),
            implicit=str(out),
            db=str(tmp_path / "missing.db"),
            days=30,
            max_events=100,
            llm_fixture=str(detect_fixture),
            trigger_by=OWNER_ROLE,
            dry_run=False,
            now="2026-12-08T12:00:00+08:00",
        )
        rc = run_detect(detect_args)
        records, _ = load_implicit(out)
        check("detect 退出码 0", rc == 0, str(rc))
        check(
            "检测命中 → surfaced",
            records[0]["status"] == "surfaced"
            and records[0]["trigger"]["quote"] == "你每次都把问题绕回我们身上",
        )

        # detect 伪造 quote 被拒
        bad_detect = tmp_path / "bad_detect.json"
        bad_detect.write_text(
            json.dumps(
                {"hits": [{"implicit_id": records[0]["id"], "evt_id": "evt_test_02", "quote": "你天天甩锅"}]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # 先把状态改回 sealed，才能进入检测
        records[0]["status"] = "sealed"
        atomic_write_jsonl(out, records)
        detect_args.llm_fixture = str(bad_detect)
        run_detect(detect_args)
        records, _ = load_implicit(out)
        check("非逐字 quote 不触发", records[0]["status"] == "sealed")

        # 状态机：awaken 需要 surfaced
        records[0]["status"] = "surfaced"
        records[0]["trigger"] = {
            "status": "detected",
            "evt_id": "evt_test_02",
            "quote": "你每次都把问题绕回我们身上",
            "by": OWNER_ROLE,
            "at": "2026-12-08T12:00:00+08:00",
            "detector": "fixture",
            "cooldown_until": "2026-12-22T12:00:00+08:00",
        }
        atomic_write_jsonl(out, records)

        awaken_fixture = tmp_path / "awaken_fixture.json"
        awaken_fixture.write_text(
            json.dumps(
                {"awakening": {"text": "行吧，我确实老把话头丢回去，这次不丢了，你先说"}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        awaken_args = argparse.Namespace(
            implicit=str(out),
            plugin_dir=str(PLUGIN_DIR_DEFAULT),
            plugin_data=str(PLUGIN_DATA_DEFAULT),
            proposal_data_dir=str(tmp_path / "proposal_data"),
            persona="default",
            db=str(tmp_path / "missing.db"),
            llm_fixture=str(awaken_fixture),
            dry_run=False,
            now="2026-12-08T12:00:00+08:00",
        )
        if load_proposal_store(PLUGIN_DIR_DEFAULT) is None:
            skipped += 1
            print("  SKIP awaken 提案构造（找不到运行时 qqq_laputa）")
        else:
            rc = run_awaken(awaken_args)
            records, _ = load_implicit(out)
            check(
                "awsaken 生成提案并转 awakened",
                rc == 0
                and records[0]["status"] == "awakened"
                and records[0]["awakening"]["proposal_id"].startswith("prop_"),
                str(records[0].get("awakening")),
            )

            # integrate：模拟提案已批准
            proposal_id = records[0]["awakening"]["proposal_id"]
            persona = "default"
            prop_dir = tmp_path / "proposal_data" / "proposals" / persona
            prop_path = prop_dir / f"{proposal_id}.json"
            proposal = json.loads(prop_path.read_text(encoding="utf-8"))
            proposal["status"] = "approved"
            proposal["reviewed_by"] = OWNER_ROLE
            proposal["applied_revision"] = 3
            prop_path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")
            integrate_args = argparse.Namespace(
                implicit=str(out),
                plugin_dir=str(PLUGIN_DIR_DEFAULT),
                proposal_data_dir=str(tmp_path / "proposal_data"),
                persona=persona,
                proposal_id=proposal_id,
                now="2026-12-08T12:05:00+08:00",
            )
            rc = run_integrate(integrate_args)
            records, _ = load_implicit(out)
            check(
                "批准后 integrate → integrated",
                rc == 0 and records[0]["status"] == "integrated",
                str(records[0]["status"]),
            )

            # rollback → sealed；R4 拒绝 → retired
            rollback_args = argparse.Namespace(
                implicit=str(out),
                implicit_id=records[0]["id"],
                reason="测试回滚",
                now="2026-12-08T12:10:00+08:00",
            )
            run_rollback(rollback_args)
            rows, _ = load_implicit(out)
            check("rollback 把 integrated 退回 sealed", rows[0]["status"] == "sealed")
            resist_args = argparse.Namespace(
                implicit=str(out),
                implicit_id=rows[0]["id"],
                type="R4",
                quote="这不是我",
                note="拒绝",
                now="2026-12-08T12:11:00+08:00",
            )
            run_resist(resist_args)
            rows, _ = load_implicit(out)
            check("R4 拒绝 → retired", rows[0]["status"] == "retired")

    # watch：增量检测 → pending 文件（C 极简）
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        watch_out = tmp_path / "implicit_sealed.jsonl"
        watch_record = json.loads(json.dumps(records[0], ensure_ascii=False))
        watch_record["id"] = "imp_watchtest0001"
        watch_record["status"] = "sealed"
        watch_record["trigger"] = {
            "status": "none", "evt_id": None, "quote": None, "by": None,
            "at": None, "detector": None, "cooldown_until": None,
        }
        watch_record["awakening"] = None
        watch_record["integration"] = None
        atomic_write_jsonl(watch_out, [watch_record])
        watch_event = {
            "id": "evt_watch_01",
            "at": "2026-12-08T11:55:00+08:00",
            "scene": "group",
            "context": "demo-room-alpha",
            "happened": "主人：你每次都把问题绕回我们身上，又来了",
            "my_action": "回复：行吧行吧",
        }
        atomic_write_jsonl(tmp_path / "watch_events.jsonl", [watch_event])
        watch_fixture = tmp_path / "watch_fixture.json"
        watch_fixture.write_text(
            json.dumps(
                {
                    "hits": [
                        {
                            "implicit_id": "imp_watchtest0001",
                            "evt_id": "evt_watch_01",
                            "quote": "你每次都把问题绕回我们身上",
                            "reason": "direct callout",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        watch_args = argparse.Namespace(
            events=str(tmp_path / "watch_events.jsonl"),
            implicit=str(watch_out),
            db=str(tmp_path / "missing.db"),
            max_events=100,
            llm_fixture=str(watch_fixture),
            trigger_by=OWNER_ROLE,
            dry_run=False,
            now="2026-12-08T12:00:00+08:00",
        )
        rc = run_watch(watch_args)
        pending_path = tmp_path / "pending_awakening.json"
        pending = (
            json.loads(pending_path.read_text(encoding="utf-8"))
            if pending_path.is_file()
            else {}
        )
        check("watch 退出码 0", rc == 0, str(rc))
        check(
            "watch 写 pending 且转第二人称",
            pending.get("implicit_id") == "imp_watchtest0001"
            and pending.get("behavior", "").startswith("你倾向")
            and pending.get("consumed_at") is None,
            str(pending),
        )
        watch_rows, _ = load_implicit(watch_out)
        check("watch 把条目转 surfaced", watch_rows[0]["status"] == "surfaced")
        check("watch 状态文件已推进", (tmp_path / "implicit_watch_state.json").is_file())

    # provisional：跨时间/场景不足 → 只记录，不 surfaced、不写 pending
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        prov_out = tmp_path / "implicit_sealed.jsonl"
        prov_record = json.loads(json.dumps(records[0], ensure_ascii=False))
        prov_record["id"] = "imp_provtest0001"
        prov_record["status"] = "sealed"
        prov_record["trigger"] = {
            "status": "none", "evt_id": None, "quote": None, "by": None,
            "at": None, "detector": None, "cooldown_until": None,
        }
        prov_record["awakening"] = None
        prov_record["integration"] = None
        prov_record["source_events"] = [
            {
                "id": "evt_prov_01", "at": "2026-12-08T11:55:00+08:00",
                "quote": "你每次都把问题绕回我们身上", "scene": "group", "context": "demo-room-alpha",
            },
            {
                "id": "evt_prov_02", "at": "2026-12-08T11:56:00+08:00",
                "quote": "又来了", "scene": "group", "context": "demo-room-alpha",
            },
            {
                "id": "evt_prov_03", "at": "2026-12-08T11:58:00+08:00",
                "quote": "每次都这样", "scene": "group", "context": "demo-room-alpha",
            },
        ]
        prov_record["depth"] = compute_depth(prov_record)
        atomic_write_jsonl(prov_out, [prov_record])
        atomic_write_jsonl(
            tmp_path / "prov_events.jsonl",
            [
                {
                    "id": "evt_prov_01", "at": "2026-12-08T11:55:00+08:00",
                    "scene": "group", "context": "demo-room-alpha",
                    "happened": "你每次都把问题绕回我们身上", "my_action": "回复：行吧",
                },
                {
                    "id": "evt_prov_02", "at": "2026-12-08T11:56:00+08:00",
                    "scene": "group", "context": "demo-room-alpha",
                    "happened": "又来了", "my_action": "回复：嗯",
                },
                {
                    "id": "evt_prov_03", "at": "2026-12-08T11:58:00+08:00",
                    "scene": "group", "context": "demo-room-alpha",
                    "happened": "每次都这样", "my_action": "回复：你别说了",
                },
            ],
        )
        prov_fixture = tmp_path / "prov_fixture.json"
        prov_fixture.write_text(
            json.dumps(
                {"hits": [{"implicit_id": "imp_provtest0001", "evt_id": "evt_prov_02", "quote": "又来了", "reason": "callout"}]},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        prov_args = argparse.Namespace(
            events=str(tmp_path / "prov_events.jsonl"),
            implicit=str(prov_out),
            db=str(tmp_path / "missing.db"),
            max_events=100,
            llm_fixture=str(prov_fixture),
            trigger_by=OWNER_ROLE,
            dry_run=False,
            now="2026-12-08T12:00:00+08:00",
        )
        rc = run_watch(prov_args)
        prov_rows, _ = load_implicit(prov_out)
        check("provisional 命中不转 surfaced", prov_rows[0]["status"] == "sealed")
        check(
            "provisional 只记录观察、不写 pending",
            len(prov_rows[0]["trigger"].get("observations") or []) == 1
            and not (tmp_path / "pending_awakening.json").exists(),
        )

    # 行为层冻结：新条目照常封存，但不写经验库
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        out = tmp_path / "implicit_sealed.jsonl"
        knowledge = tmp_path / "self_knowledge.jsonl"
        fixture = tmp_path / "freeze_fixture.json"
        fixture.write_text(
            json.dumps({"implicits": [raw_candidate]}, ensure_ascii=False), encoding="utf-8"
        )
        (tmp_path / BEHAVIOR_FREEZE_NAME).write_text("frozen by self-test", encoding="utf-8")
        atomic_write_jsonl(tmp_path / "events.jsonl", events)
        args = argparse.Namespace(
            events=str(tmp_path / "events.jsonl"),
            knowledge=str(knowledge),
            out=str(out),
            days=30,
            max_events=100,
            llm_fixture=str(fixture),
            emit_experience=True,
            dry_run=False,
            now="2026-12-08T12:00:00+08:00",
        )
        rc = run_build(args)
        check("冻结时 build 仍封存内隐条目", rc == 0 and out.is_file(), str(rc))
        check(
            "冻结时经验库不新增",
            not knowledge.exists() or len(load_knowledge(knowledge)) == 0,
        )

    # 安全回归：群友指出 / 陈旧事件都只记录，不写 pending
    for label, trigger_by, event_at, state_at in (
        ("群友指出不注入", "other", "2026-12-08T11:55:00+08:00", None),
        ("陈旧事件不注入", OWNER_ROLE, "2026-12-08T10:30:00+08:00", "2026-12-08T10:00:00+08:00"),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out = tmp_path / "implicit_sealed.jsonl"
            record = json.loads(json.dumps(records[0], ensure_ascii=False))
            record["id"] = "imp_gate" + str(abs(hash(label)))[:8]
            record["status"] = "sealed"
            record["trigger"] = {
                "status": "none", "evt_id": None, "quote": None, "by": None,
                "at": None, "detector": None, "cooldown_until": None,
            }
            record["awakening"] = None
            record["integration"] = None
            record["depth"] = compute_depth(record)
            atomic_write_jsonl(out, [record])
            event = {
                "id": "evt_gate_01", "at": event_at, "scene": "group",
                "context": "demo-room-alpha", "happened": "你每次都把问题绕回我们身上",
                "my_action": "回复：行吧",
            }
            atomic_write_jsonl(tmp_path / "events.jsonl", [event])
            if state_at:
                atomic_write_json(
                    tmp_path / "implicit_watch_state.json", {"last_event_at": state_at}
                )
            fixture = tmp_path / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {"hits": [{"implicit_id": record["id"], "evt_id": "evt_gate_01", "quote": "你每次都把问题绕回我们身上"}]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                events=str(tmp_path / "events.jsonl"),
                implicit=str(out),
                db=str(tmp_path / "missing.db"),
                max_events=100,
                llm_fixture=str(fixture),
                trigger_by=trigger_by,
                dry_run=False,
                now="2026-12-08T12:00:00+08:00",
            )
            run_watch(args)
            rows, _ = load_implicit(out)
            check(
                label,
                rows[0]["status"] == "sealed"
                and len(rows[0]["trigger"].get("observations") or []) == 1
                and not (tmp_path / "pending_awakening.json").exists(),
                str(rows[0].get("trigger")),
            )

    # ---------------- EC（情绪条件化型）v0.1：19 条 ----------------
    ec_base = {"schema_version": 1, "scene": "group", "participants": ["群友A", "角色"]}
    ec_events = [
        {**ec_base, "id": "evt_ec_01", "at": "2026-11-01T20:00:00+08:00", "context": "ec-room-c",
         "happened": "群友A在群里公开说：你这人就是这样，永远靠不住",
         "my_action": "我只回了个嗯"},
        {**ec_base, "id": "evt_ec_02", "at": "2026-11-10T21:00:00+08:00", "context": "ec-room-a",
         "happened": "类似的可靠性话题又出现，有人让我当场保证",
         "my_action": "我很快结束话题，说「先这样」"},
        {**ec_base, "id": "evt_ec_03", "at": "2026-11-12T19:00:00+08:00", "context": "ec-room-a",
         "happened": "同一类话题再次被提起，对方要求我给承诺",
         "my_action": "我把回复缩短，说「回头再说」"},
    ]
    ec_by_id = {e["id"]: e for e in ec_events}

    def ec_candidate() -> dict:
        return {
            "pattern_type": "emotional_conditioning",
            "pattern": "在有人公开否定我、类似话题再次出现时，我倾向很快结束话题，不做保证",
            "pattern_tags": {"scene": "group", "room": "ec-room-a", "topic": "可靠性评价"},
            "hypothesis_speculative": None,
            "cues": ["又来了", "你每次都这样", "不敢给准话"],
            "derived_experience": {
                "situation": "在有人公开否定我、类似话题再次出现时",
                "tendency": "我倾向很快结束话题，不做保证",
            },
            "conditioning": {
                "event_id": "evt_ec_01",
                "quote": "你这人就是这样，永远靠不住",
                "severity_signals": ["blame", "public_conflict"],
                "severity_basis": "公开否定人格、当众指出",
            },
            "similarity_basis": "都是公开场合、都涉及可靠性评价、都由同一类人提起",
            "evidence": [
                {"id": "evt_ec_01", "quote": "你这人就是这样，永远靠不住", "role": "conditioning"},
                {"id": "evt_ec_02", "quote": "先这样", "role": "response", "reaction_type": "shorten"},
                {"id": "evt_ec_03", "quote": "回头再说", "role": "response", "reaction_type": "shorten"},
            ],
        }

    def ec_record(cid="imp_ec_test", confirmed=True, pattern=None) -> dict:
        raw = ec_candidate()
        if pattern:
            raw["pattern"] = pattern
            raw["derived_experience"]["situation"] = pattern.rsplit("，", 1)[0]
        cleaned_ec, _, reason_ec = validate_candidate(raw, ec_by_id, [])
        if cleaned_ec is None:
            raise RuntimeError(f"EC fixture 不合法：{reason_ec}")
        record = {
            "schema_version": 1, "id": cid,
            "created_at": "2026-11-01T20:00:00+08:00", "updated_at": "2026-11-01T20:00:00+08:00",
            "status": "sealed", "pattern_type": "emotional_conditioning",
            "pattern": cleaned_ec["pattern"], "pattern_tags": cleaned_ec["pattern_tags"],
            "hypothesis_speculative": None, "hypothesis_policy": "never_injected",
            "style_hint": [], "cues": cleaned_ec["cues"], "derived": cleaned_ec["derived"],
            "source_events": cleaned_ec["source_events"],
            "conditioning": dict(cleaned_ec["conditioning"]),
            "similarity_basis": cleaned_ec["similarity_basis"],
            "trigger": {"status": "none", "evt_id": None, "quote": None, "by": None,
                        "at": None, "detector": None, "cooldown_until": None},
            "awakening": None, "integration": None, "revisions": [],
        }
        if confirmed:
            record["conditioning"]["confirmed_by"] = OWNER_ROLE
            record["conditioning"]["confirmed_at"] = "2026-12-01T00:00:00+08:00"
        record["depth"] = compute_depth(record)
        return record

    cleaned_ec, warn_ec, reason_ec = validate_candidate(ec_candidate(), ec_by_id, [])
    check("EC 结构合法通过", cleaned_ec is not None, reason_ec)
    check("EC 合法 + 已确认 → deep",
          ec_record(confirmed=True)["depth"]["grade"] == "deep",
          str(ec_record(confirmed=True)["depth"]))
    check("EC 合法 + 未确认 → provisional（awaiting_human_confirmation）",
          ec_record(confirmed=False)["depth"]["grade"] == "provisional"
          and ec_record(confirmed=False)["depth"]["reason"] == "awaiting_human_confirmation",
          str(ec_record(confirmed=False)["depth"]))

    early = {e["id"]: dict(e) for e in ec_events}
    early["evt_ec_02"]["at"] = "2026-10-01T21:00:00+08:00"
    _, _, r = validate_candidate(ec_candidate(), early, [])
    check("response 早于 conditioning → 拒绝", "严格晚于" in r, r)

    same_event = ec_candidate()
    same_event["evidence"][1] = {"id": "evt_ec_01", "quote": "你这人就是这样，永远靠不住", "role": "response", "reaction_type": "shorten"}
    _, _, r = validate_candidate(same_event, ec_by_id, [])
    check("同一事件既 conditioning 又 response → 拒绝", "同一事件" in r, r)

    self_report = ec_candidate()
    self_report["conditioning"]["severity_signals"] = ["我很受伤"]
    _, _, r = validate_candidate(self_report, ec_by_id, [])
    check("severity 用自述感受 → 拒绝", "非法" in r, r)

    wrong_scene = {e["id"]: dict(e) for e in ec_events}
    wrong_scene["evt_ec_02"]["scene"] = "private"
    _, _, r = validate_candidate(ec_candidate(), wrong_scene, [])
    check("response 场景 ≠ 记录场景 → 拒绝", "场景" in r, r)

    two = ec_candidate()
    two["evidence"] = two["evidence"][:2]
    ok_two, _, r_two = validate_candidate(two, ec_by_id, [])
    check("EC 2 条证据通过", ok_two is not None, r_two)
    habit_two = json.loads(json.dumps(raw_candidate))
    habit_two["evidence"] = habit_two["evidence"][:2]
    _, _, r_habit = validate_candidate(habit_two, events_by_id, [])
    check("habit 2 条证据仍拒绝", "证据不足" in r_habit, r_habit)

    no_type = {"source_events": ec_events[:2]}
    check("缺 pattern_type → 按 habit 读取",
          compute_depth(no_type)["path"] == "habit"
          and not validate_implicit_record({
              "schema_version": 1, "id": "imp_old", "status": "sealed",
              "pattern": "在有人公开否定我时，我倾向很快结束话题",
              "source_events": ec_events[:3],
              "derived": {"situation": "在有人公开否定我时", "tendency": "我倾向很快结束话题"},
          }))

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        relabel_file = tmp_path / "implicit.jsonl"
        rec = ec_record(confirmed=True)
        atomic_write_jsonl(relabel_file, [rec])
        rc = run_relabel(argparse.Namespace(
            implicit=str(relabel_file), implicit_id=rec["id"], to="habit",
            operator=OWNER_ROLE, yes=True, reason="改为习惯型", dry_run=False,
            now="2026-12-09T12:00:00+08:00",
        ))
        after = load_implicit(relabel_file)[0][0]
        check("relabel EC→habit：id 不变、确认清空、revision 落盘",
              rc == 0 and after["id"] == rec["id"] and after["pattern_type"] == "habit"
              and after["conditioning"]["confirmed_by"] is None
              and "relabel" in (after["revisions"][-1]["reason"] if after["revisions"] else ""),
              json.dumps(after.get("conditioning"), ensure_ascii=False))

        invalid_file = tmp_path / "invalid.jsonl"
        habit_rec = ec_record(confirmed=False)
        habit_rec["pattern_type"] = "habit"
        habit_rec.pop("conditioning", None)
        habit_rec.pop("similarity_basis", None)
        atomic_write_jsonl(invalid_file, [habit_rec])
        before_text = invalid_file.read_text(encoding="utf-8")
        rc = run_relabel(argparse.Namespace(
            implicit=str(invalid_file), implicit_id=habit_rec["id"], to="emotional_conditioning",
            operator=OWNER_ROLE, yes=True, reason="测试", dry_run=False,
            now="2026-12-09T12:00:00+08:00",
        ))
        check("relabel 到 EC 但结构不合法 → 拒绝、不写盘",
              rc != 0 and invalid_file.read_text(encoding="utf-8") == before_text)

        confirm_file = tmp_path / "confirm.jsonl"
        rec2 = ec_record(cid="imp_confirm", confirmed=False)
        atomic_write_jsonl(confirm_file, [rec2])
        before_text = confirm_file.read_text(encoding="utf-8")
        rc = run_confirm(argparse.Namespace(
            implicit=str(confirm_file), implicit_id=rec2["id"], operator="other",
            yes=True, reason="", override_same_context=False, dry_run=False,
            now="2026-12-09T12:00:00+08:00",
        ))
        check("非主人执行 confirm → 拒绝",
              rc != 0 and confirm_file.read_text(encoding="utf-8") == before_text)

        rc = run_confirm(argparse.Namespace(
            implicit=str(confirm_file), implicit_id=rec2["id"], operator=OWNER_ROLE,
            yes=True, reason="确认强负性与类似情境", override_same_context=False, dry_run=False,
            now="2026-12-09T12:00:00+08:00",
        ))
        confirmed = load_implicit(confirm_file)[0][0]
        check("主人 confirm → confirmed_by 写入、depth 重算",
              rc == 0 and confirmed["conditioning"]["confirmed_by"] == OWNER_ROLE
              and confirmed["depth"]["grade"] == "deep",
              str(confirmed.get("depth")))

    existing_habit = {
        "id": "imp_habit_conflict", "pattern_type": "habit",
        "pattern": cleaned_ec["pattern"], "pattern_tags": cleaned_ec["pattern_tags"],
        "source_events": cleaned_ec["source_events"][:1], "revisions": [], "status": "sealed",
        "derived": cleaned_ec["derived"],
    }
    merged, notes = merge_implicit([existing_habit], [cleaned_ec], parse_time("2026-12-09T12:00:00+08:00"))
    check("合并类型冲突：保留既有类型 + note",
          merged[0]["pattern_type"] == "habit"
          and any("类型冲突" in note for note in notes),
          str(notes))

    leak_text = "你这人就是这样，永远靠不住，我认"
    ok_awake, reason_awake = _awakening_is_clean(leak_text, ec_record())
    check("awaken 文本与 conditioning quote 8 字重叠 → 拒绝",
          not ok_awake and "泄漏" in reason_awake, reason_awake)

    mismatch = ec_candidate()
    mismatch["conditioning"]["quote"] = "编造的引用"
    _, _, r = validate_candidate(mismatch, ec_by_id, [])
    check("conditioning.quote 与主事件不一致 → 拒绝", "不一致" in r, r)

    same_ctx = {e["id"]: dict(e) for e in ec_events}
    same_ctx["evt_ec_02"]["context"] = "ec-room-c"
    same_ctx["evt_ec_02"]["at"] = "2026-11-01T20:30:00+08:00"
    _, _, r = validate_candidate(ec_candidate(), same_ctx, [])
    check("同 context 且 <1h → 拒绝（除非 confirm 覆盖）", "同会话且不足 1 小时" in r, r)

    no_room = ec_candidate()
    no_room["pattern_tags"]["room"] = "ec-room-z"
    _, _, r = validate_candidate(no_room, ec_by_id, [])
    check("response 里没有 pattern_tags.room → 拒绝", "主会话" in r, r)

    leak_derived = ec_candidate()
    leak_derived["derived_experience"]["tendency"] = "你这人就是这样，永远靠不住，我很快收尾"
    _, _, r = validate_candidate(leak_derived, ec_by_id, [])
    check("derived.tendency 与 conditioning quote 8 字重叠 → 拒绝", "泄漏" in r, r)

    src = Path(__file__).read_text(encoding="utf-8")
    production = src[: src.index("def _self_test")]
    run_confirm_at = production.index("def run_confirm")
    run_unconfirm_at = production.index("def run_unconfirm")
    leak_lines = []
    for line in production.splitlines():
        if 'confirmed_by"] =' in line and "None" not in line:
            pos = production.index(line)
            if not (run_confirm_at <= pos < run_unconfirm_at):
                leak_lines.append(line.strip())
    check("断言管线没有写 confirmed_by 的代码路径（grep 级）", not leak_lines, str(leak_lines))

    trigger_events = [
        {**ec_base, "id": "evt_ec_trig1", "at": "2026-12-08T20:00:00+08:00", "context": "ec-room-a",
         "happened": "你是不是每次都这样，一被质疑就缩回去？", "my_action": "我沉默了一会"},
        {**ec_base, "id": "evt_ec_trig2", "at": "2026-12-08T20:05:00+08:00", "context": "ec-room-a",
         "happened": "又来了，你每次都先结束话题", "my_action": "我说「先这样」"},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        multi_file = tmp_path / "multi.jsonl"
        r1 = ec_record(cid="imp_ec_multi1", confirmed=True)
        r2 = ec_record(cid="imp_ec_multi2", confirmed=True,
                       pattern="在被当众质疑可靠性、类似话题再次出现时，我倾向很快收尾，不给承诺")
        atomic_write_jsonl(multi_file, [r1, r2])
        ev_file = tmp_path / "events.jsonl"
        atomic_write_jsonl(ev_file, trigger_events)
        fix = tmp_path / "detect.json"
        fix.write_text(json.dumps({"hits": [
            {"implicit_id": r1["id"], "evt_id": "evt_ec_trig1", "quote": "一被质疑就缩回去", "reason": "指出模式"},
            {"implicit_id": r2["id"], "evt_id": "evt_ec_trig2", "quote": "每次都先结束话题", "reason": "指出模式"},
        ]}, ensure_ascii=False), encoding="utf-8")
        run_detect(argparse.Namespace(
            events=str(ev_file), implicit=str(multi_file), db=str(tmp_path / "missing.db"),
            days=3, max_events=100, llm_fixture=str(fix), trigger_by=OWNER_ROLE,
            dry_run=False, now="2026-12-09T12:30:00+08:00",
        ))
        states = {rec["id"]: rec["status"] for rec in load_implicit(multi_file)[0]}
        check("同一轮多条 deep → 只第一条 surfaced，其余 sealed",
              states.get(r1["id"]) == "surfaced" and states.get(r2["id"]) == "sealed",
              str(states))

    # ---------------- 发言者核验 / 外部消息源（2026-12-09 修复） ----------------

    def _detect_once(rec: dict, *, speaker_flag, cid: str) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            record = json.loads(json.dumps(rec))
            record["id"] = cid
            record["status"] = "sealed"
            record["trigger"] = {"status": "none", "evt_id": None, "quote": None,
                                 "by": None, "at": None, "detector": None, "cooldown_until": None}
            atomic_write_jsonl(tmp_path / "imp.jsonl", [record])
            event = {
                **ec_base, "id": "evt_speaker", "at": "2026-12-08T20:00:00+08:00",
                "context": "ec-room-a", "happened": "你是不是每次都这样，一被质疑就缩回去？",
                "my_action": "我沉默了一会",
            }
            if speaker_flag is not None:
                event["speaker_is_owner"] = speaker_flag
            atomic_write_jsonl(tmp_path / "events.jsonl", [event])
            fix = tmp_path / "detect.json"
            fix.write_text(json.dumps({"hits": [{
                "implicit_id": cid, "evt_id": "evt_speaker",
                "quote": "一被质疑就缩回去", "reason": "指出模式",
            }]}, ensure_ascii=False), encoding="utf-8")
            run_detect(argparse.Namespace(
                events=str(tmp_path / "events.jsonl"), implicit=str(tmp_path / "imp.jsonl"),
                db="", days=3, max_events=100, llm_fixture=str(fix),
                trigger_by="event", dry_run=False, now="2026-12-09T12:30:00+08:00",
            ))
            return load_implicit(tmp_path / "imp.jsonl")[0][0]["status"]

    base_rec = ec_record(cid="tmp_speaker", confirmed=True)
    check("发言人=主人（按事件核验）→ surfaced",
          _detect_once(base_rec, speaker_flag=True, cid="imp_spk_owner") == "surfaced")
    check("发言人=非主人 → 保持 sealed",
          _detect_once(base_rec, speaker_flag=False, cid="imp_spk_other") == "sealed")
    check("发言人身份缺失 → 保持 sealed（保守，不默认主人）",
          _detect_once(base_rec, speaker_flag=None, cid="imp_spk_missing") == "sealed")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        fixture = tmp_path / "awake.json"
        fixture.write_text(json.dumps({
            "awakening": {"text": "行吧，被你说中了，一被公开否定我就很快收尾，不给准话"}
        }, ensure_ascii=False), encoding="utf-8")

        def _surfaced(cid: str) -> dict:
            record = ec_record(cid=cid, confirmed=True)
            record["status"] = "surfaced"
            record["trigger"] = {
                "status": "detected", "evt_id": "evt_ec_trig1",
                "quote": "一被质疑就缩回去", "by": OWNER_ROLE,
                "at": "2026-12-08T20:00:00+08:00", "detector": "fixture",
                "cooldown_until": "2026-12-22T20:00:00+08:00",
            }
            return record

        ok_file = tmp_path / "ok.jsonl"
        atomic_write_jsonl(ok_file, [_surfaced("imp_resolver_ok")])

        def resolver(quote, at):
            return {"message_id": "m1", "timestamp": "2026-12-08T20:00:00+08:00",
                    "session_id": "s1", "text": quote}

        code = run_awaken(argparse.Namespace(
            implicit=str(ok_file), plugin_dir=str(PLUGIN_DIR_DEFAULT),
            plugin_data=str(PLUGIN_DATA_DEFAULT),
            proposal_data_dir=str(tmp_path / "proposals"), persona="default", db="",
            llm_fixture=str(fixture), dry_run=False, now="2026-12-09T12:30:00+08:00",
            owner_message_resolver=resolver, proposal_store_file=None,
        ))
        after = load_implicit(ok_file)[0][0]
        check("外部消息源核验后生成提案",
              code == 0 and after["status"] == "awakened"
              and bool((after.get("awakening") or {}).get("proposal_id")),
              str(after.get("awakening")))

        bad_file = tmp_path / "bad.jsonl"
        atomic_write_jsonl(bad_file, [_surfaced("imp_resolver_missing")])
        code = run_awaken(argparse.Namespace(
            implicit=str(bad_file), plugin_dir=str(PLUGIN_DIR_DEFAULT),
            plugin_data=str(PLUGIN_DATA_DEFAULT),
            proposal_data_dir=str(tmp_path / "proposals2"), persona="default", db="",
            llm_fixture=None, dry_run=False, now="2026-12-09T12:30:00+08:00",
            owner_message_resolver=lambda quote, at: None, proposal_store_file=None,
        ))
        after = load_implicit(bad_file)[0][0]
        check("消息源无法核实 → 拒绝推进（保持 surfaced、不生成提案）",
              after["status"] == "surfaced" and not after.get("awakening"),
              str(after.get("status")))

    # 注入隔离：宿主注入源码不得引用内隐档案。
    # 只有显式设置 IMPLICIT_HOST_PLUGIN_DIR 时才检查（适配器接入后跑这条才有意义）。
    host_plugin_dir = os.environ.get("IMPLICIT_HOST_PLUGIN_DIR", "").strip()
    leaked = []
    if host_plugin_dir:
        for name in ("injection.py", "plugin.py"):
            path = Path(host_plugin_dir) / name
            if path.is_file() and "implicit" in path.read_text(encoding="utf-8", errors="ignore"):
                leaked.append(name)
    check("宿主注入源码不引用 implicit 文件", not leaked, str(leaked))

    print(f"\n结果：PASS={passed} FAIL={failed} SKIP={skipped}")
    return 0 if failed == 0 else 1


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="内隐层最小骨架 v0（不注入提示词）")
    parser.add_argument("--self-test", action="store_true", help="离线自检全链路")
    sub = parser.add_subparsers(dest="command")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--events", default=str(EVENTS_DEFAULT))
    common.add_argument("--knowledge", default=str(KNOWLEDGE_DEFAULT))
    common.add_argument("--implicit", default=str(OUT_DEFAULT))
    common.add_argument("--db", default=str(DB_DEFAULT))
    common.add_argument("--days", type=int, default=3)
    common.add_argument("--max-events", type=int, default=MAX_EVENTS)
    common.add_argument("--now", default=None, help="固定当前时间（测试用）")
    common.add_argument("--llm-fixture", default=None, help="离线模型响应 JSON")
    common.add_argument("--dry-run", action="store_true")

    build = sub.add_parser("build", parents=[common], help="从体验流提炼内隐条目")
    build.add_argument("--out", default=str(OUT_DEFAULT))
    build.add_argument("--emit-experience", action="store_true", help="把派生句写进经验库（行为层）")
    build.set_defaults(func=run_build)

    detect = sub.add_parser("detect", parents=[common], help="检测是否有人指出了封存模式")
    detect.add_argument(
        "--trigger-by", choices=["auto", OWNER_ROLE, "other"], default="auto",
        help="指出者；auto 会回数据库核对主人身份",
    )
    detect.set_defaults(func=run_detect)

    watch = sub.add_parser(
        "watch", parents=[common], help="增量扫描被说破并写一次性 pending（C 极简）"
    )
    watch.add_argument(
        "--trigger-by", choices=["auto", OWNER_ROLE, "other"], default="auto"
    )
    watch.set_defaults(func=run_watch)

    awaken = sub.add_parser("awaken", parents=[common], help="为被说破的模式生成承认与叙事提案")
    awaken.add_argument("--plugin-dir", default=str(PLUGIN_DIR_DEFAULT))
    awaken.add_argument("--plugin-data", default=str(PLUGIN_DATA_DEFAULT))
    awaken.add_argument("--proposal-data-dir", default=str(PLUGIN_DATA_DEFAULT))
    awaken.add_argument("--persona", default=None)
    awaken.add_argument("--proposal-store-file", default="", help="提案链模块文件名（默认 proposal_store.py）")
    awaken.set_defaults(func=run_awaken)

    integrate = sub.add_parser("integrate", parents=[common], help="批准后标记和解")
    integrate.add_argument("--plugin-dir", default=str(PLUGIN_DIR_DEFAULT))
    integrate.add_argument("--proposal-data-dir", default=str(PLUGIN_DATA_DEFAULT))
    integrate.add_argument("--persona", default=None)
    integrate.add_argument("--proposal-store-file", default="", help="提案链模块文件名（默认 proposal_store.py）")
    integrate.add_argument("--proposal-id", required=True)
    integrate.set_defaults(func=run_integrate)

    confirm = sub.add_parser(
        "confirm", parents=[common], help="人工确认 EC conditioning（主人 + --yes）"
    )
    confirm.add_argument("--implicit-id", required=True)
    confirm.add_argument("--operator", default="", help="操作者；必须是主人角色")
    confirm.add_argument("--yes", action="store_true", help="显式确认（人工闸门）")
    confirm.add_argument("--reason", default="")
    confirm.add_argument(
        "--override-same-context",
        action="store_true",
        help="仅覆盖「同会话 <1 小时」这一条结构限制，必须同时写 --reason",
    )
    confirm.set_defaults(func=run_confirm)

    unconfirm = sub.add_parser(
        "unconfirm", parents=[common], help="撤销 EC 人工确认（退回 provisional）"
    )
    unconfirm.add_argument("--implicit-id", required=True)
    unconfirm.add_argument("--operator", default="")
    unconfirm.add_argument("--yes", action="store_true")
    unconfirm.add_argument("--reason", default="")
    unconfirm.set_defaults(func=run_unconfirm)

    relabel = sub.add_parser(
        "relabel", parents=[common], help="改模式类型（habit ↔ emotional_conditioning）"
    )
    relabel.add_argument("--implicit-id", required=True)
    relabel.add_argument("--to", required=True, choices=list(PATTERN_TYPES))
    relabel.add_argument("--operator", default="")
    relabel.add_argument("--yes", action="store_true")
    relabel.add_argument("--reason", required=True)
    relabel.set_defaults(func=run_relabel)

    resist = sub.add_parser("resist", parents=[common], help="记录承认阻力 R1–R5（人工）")
    resist.add_argument("--implicit-id", required=True)
    resist.add_argument("--type", required=True, choices=list(RESIST_TYPES))
    resist.add_argument("--quote", default="")
    resist.add_argument("--note", default="")
    resist.set_defaults(func=run_resist)

    backfill = sub.add_parser("backfill", parents=[common], help="回填旧条目的 scene/depth/style（幂等）")
    backfill.set_defaults(func=run_backfill)

    rollback = sub.add_parser("rollback", parents=[common], help="承认后回滚到 sealed（人工）")
    rollback.add_argument("--implicit-id", required=True)
    rollback.add_argument("--reason", required=True)
    rollback.set_defaults(func=run_rollback)

    listing = sub.add_parser("list", parents=[common], help="列出内隐档案")
    listing.set_defaults(func=run_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except Fatal as exc:
        print(f"[fatal] {exc}")
        return 2
    except InvalidOutput as exc:
        print(f"[invalid] {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
