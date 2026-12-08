# -*- coding: utf-8 -*-
"""implicit-layer 的麦麦（MaiBot）适配插件。

自包含：不依赖 qqq.self / qqq.laputa 也能跑。
- 自己挂 hook 采集最小体验流（chat.receive.after_process + maisaka.replyer.after_response）；
- 自己提供本地提案链（implicit_proposal_store.py），批准走 `/implicit approve`（主人命令）；
- 如果宿主机上安装了 qqq.laputa，可把 `data.laputa_dir` 指过去复用它的提案链。

边界（与核心一致，MUST NEVER 违反）：
- 内隐原文永不注入 prompt；
- 不提供读取 implicit_sealed.jsonl 的命令 / 工具；
- 承认句只承认行为，不解释原因；
- confirm / relabel / approve 只认主人。
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from maibot_sdk import Command, Field, HookHandler, MaiBotPlugin, PluginConfigBase
from maibot_sdk.types import HookMode

# 按文件路径加载核心，避免与其他插件的同名模块串台。
_CORE_PATH = Path(__file__).resolve().parent / "implicit_layer.py"
_CORE_SPEC = importlib.util.spec_from_file_location("implicit_layer_core", _CORE_PATH)
if _CORE_SPEC is None or _CORE_SPEC.loader is None:
    raise ImportError(f"无法加载核心：{_CORE_PATH}")
core = importlib.util.module_from_spec(_CORE_SPEC)
_CORE_SPEC.loader.exec_module(core)

PLUGIN_ID = "qqq.implicit"
PROPOSAL_STORE_FILE = "implicit_proposal_store.py"
PERSONA_ID = "default"

# 最小脱敏：密钥、token、邮箱、手机号、身份证、长数字。
_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|pwd|authorization|cookie|sessdata)\b\s*[:=：]\s*['\"]?([A-Za-z0-9\-_./+=]{6,})"),
    re.compile(r"(?i)\bbearer\s+([A-Za-z0-9\-_./+=]{10,})"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
]


class PluginSection(PluginConfigBase):
    __ui_label__ = "插件"
    enabled: bool = Field(default=True, description="是否启用内隐旁路")
    config_version: str = Field(default="1.0.0", description="配置版本")
    owner_role: str = Field(default="owner", description="主人角色名（写入确认记录）")
    owner_user_id: str = Field(default="", description="主人 user_id；confirm/relabel/approve 只认这个 ID")


class DataSection(PluginConfigBase):
    __ui_label__ = "数据"
    events_file: str = Field(default="events.jsonl", description="体验流文件名")
    implicit_file: str = Field(default="implicit_sealed.jsonl", description="内隐档案文件名")
    knowledge_file: str = Field(default="self_knowledge.jsonl", description="经验库文件名")
    proposals_dir: str = Field(default="proposals", description="本地提案目录")
    laputa_dir: str = Field(default="", description="可选：qqq_laputa 插件目录；留空则用本地提案链")


class LLMSection(PluginConfigBase):
    __ui_label__ = "模型"
    base_url: str = Field(default="", description="OpenAI 兼容端点，如 https://api.example.com/v1")
    api_key: str = Field(default="", description="API Key")
    model: str = Field(default="", description="模型名")
    temperature: float = Field(default=0.4, ge=0.0, le=2.0)


class ScheduleSection(PluginConfigBase):
    __ui_label__ = "定时"
    auto_build: bool = Field(default=False, description="是否定时跑 build + detect（默认关，避免意外成本）")
    interval_hours: int = Field(default=24, ge=1, le=168, description="定时间隔（小时）")


class ImplicitConfig(PluginConfigBase):
    __ui_label__ = "内隐旁路"
    plugin: PluginSection = Field(default_factory=PluginSection)
    data: DataSection = Field(default_factory=DataSection)
    llm: LLMSection = Field(default_factory=LLMSection)
    schedule: ScheduleSection = Field(default_factory=ScheduleSection)


def _iso_now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sanitize(text: str) -> str:
    clean = text or ""
    for pattern in _SECRET_PATTERNS:
        clean = pattern.sub("[已脱敏]", clean)
    return clean


class ImplicitPlugin(MaiBotPlugin):
    config_model = ImplicitConfig

    def __init__(self) -> None:
        super().__init__()
        self._data_dir: Path | None = None
        self._paths: dict[str, Path] = {}
        self._inbound: dict[str, dict[str, Any]] = {}
        self._task: asyncio.Task | None = None
        self._stopping = False

    # ------------------------------------------------------------ 生命周期

    async def on_load(self) -> None:
        self._stopping = False
        self._refresh_paths()
        core.OWNER_ROLE = str(self.config.plugin.owner_role or "owner")
        core.OWNER_ID = str(self.config.plugin.owner_user_id or "")
        core.OWNER_QQ_DEFAULT = core.OWNER_ID
        self._ensure_persona()
        self.ctx.logger.info(
            "[implicit] 已加载：data_dir=%s proposals=%s auto=%s",
            self._data_dir, self._paths.get("proposals"), self.config.schedule.auto_build,
        )
        if self.config.schedule.auto_build:
            self._task = asyncio.create_task(self._auto_loop(), name="implicit-auto")

    async def on_unload(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def on_config_update(self, scope: str, config_data: dict, version: str) -> None:
        self._refresh_paths()
        core.OWNER_ROLE = str(self.config.plugin.owner_role or "owner")
        core.OWNER_ID = str(self.config.plugin.owner_user_id or "")
        core.OWNER_QQ_DEFAULT = core.OWNER_ID

    def _refresh_paths(self) -> None:
        try:
            data_dir = Path(self.ctx.paths.data_dir)
        except Exception:
            data_dir = Path("data") / "plugins" / PLUGIN_ID
        data_dir.mkdir(parents=True, exist_ok=True)
        self._data_dir = data_dir
        self._paths = {
            "events": data_dir / str(self.config.data.events_file or "events.jsonl"),
            "implicit": data_dir / str(self.config.data.implicit_file or "implicit_sealed.jsonl"),
            "knowledge": data_dir / str(self.config.data.knowledge_file or "self_knowledge.jsonl"),
            "proposals": data_dir / str(self.config.data.proposals_dir or "proposals"),
            "persona": data_dir / "personas" / PERSONA_ID / "IDENTITY.MD",
            "messages": data_dir / "messages.jsonl",
        }
        for key in ("proposals", "persona"):
            self._paths[key].parent.mkdir(parents=True, exist_ok=True)

    def _ensure_persona(self) -> None:
        path = self._paths["persona"]
        if not path.exists():
            path.write_text(
                "# 身份（内隐层占位）\n\n"
                "这个文件由内隐层插件创建，只用于提案的「文件未变」哈希校验；"
                "不会修改你的人格设定。如果安装了 qqq.laputa，请在配置里把 laputa_dir 指过去。\n",
                encoding="utf-8",
            )

    def _append_message(self, record: dict) -> None:
        """本地消息索引：只用于把触发原话逐字对回主人消息，不提供任何读取命令。"""
        path = self._paths.get("messages")
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("[implicit] 消息索引写入失败：%s", exc)

    def _resolve_owner_message(self, quote: str, at: Any) -> dict | None:
        """在本地索引里找唯一一条主人消息；找不到或不止一条就返回 None（拒绝推进）。"""
        owner = str(self.config.plugin.owner_user_id or "").strip()
        if not owner or not quote:
            return None
        path = self._paths.get("messages")
        if path is None or not path.is_file():
            return None
        when = core.parse_time(str(at)) if at else None
        matches: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines()[-5000:]:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if str(record.get("user_id") or "") != owner:
                continue
            if quote not in str(record.get("text") or ""):
                continue
            if when is not None:
                rec_time = core.parse_time(str(record.get("at") or ""))
                if rec_time is None or abs((rec_time - when).total_seconds()) > 600:
                    continue
            matches.append(record)
        if len(matches) != 1:
            return None
        record = matches[0]
        return {
            "message_id": str(record.get("message_id") or ""),
            "timestamp": str(record.get("at") or ""),
            "session_id": str(record.get("session_id") or ""),
            "text": str(record.get("text") or ""),
        }

    def _enabled(self) -> bool:
        try:
            return bool(self.config.plugin.enabled)
        except RuntimeError:
            return True

    # ------------------------------------------------------------ 体验流采集

    @HookHandler(
        "chat.receive.after_process",
        name="implicit_observe_inbound",
        description="旁路缓存入站消息，供紧接着的回复生成一条体验事件",
        mode=HookMode.OBSERVE,
        timeout_ms=2000,
    )
    async def observe_inbound(self, message: dict | None = None, **kwargs: Any) -> None:
        if not self._enabled():
            return
        try:
            payload = message if isinstance(message, dict) else {}
            session_id = str(payload.get("session_id") or "").strip()
            if not session_id:
                return
            info = payload.get("message_info") if isinstance(payload.get("message_info"), dict) else {}
            user_info = info.get("user_info") if isinstance(info.get("user_info"), dict) else {}
            group_info = info.get("group_info") if isinstance(info.get("group_info"), dict) else {}
            text = payload.get("processed_plain_text")
            text = text.strip() if isinstance(text, str) else ""
            if not text:
                return
            owner_id = str(self.config.plugin.owner_user_id or "").strip()
            user_id = str(user_info.get("user_id") or "").strip()
            self._inbound[session_id] = {
                "text": _sanitize(text),
                "nickname": str(
                    user_info.get("user_cardname") or user_info.get("user_nickname") or ""
                ).strip(),
                "user_id": user_id,
                "is_owner": bool(owner_id) and user_id == owner_id,
                "message_id": str(payload.get("message_id") or ""),
                "group_id": str(group_info.get("group_id") or ""),
                "at": time.time(),
                "at_iso": _iso_now(),
            }
            self._append_message({
                "message_id": self._inbound[session_id]["message_id"],
                "user_id": user_id,
                "session_id": session_id,
                "text": self._inbound[session_id]["text"],
                "at": self._inbound[session_id]["at_iso"],
            })
            if len(self._inbound) > 200:
                oldest = min(self._inbound, key=lambda key: self._inbound[key]["at"])
                self._inbound.pop(oldest, None)
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("[implicit] 入站缓存失败：%s", exc)

    @HookHandler(
        "maisaka.replyer.after_response",
        name="implicit_observe_reply",
        description="把一次回复与上一条入站合成 ExperienceEvent 落盘（只观察，不干预）",
        mode=HookMode.OBSERVE,
        timeout_ms=2000,
    )
    async def observe_reply(
        self, response: str = "", session_id: str = "", reply_message_id: str = "", **kwargs: Any
    ) -> None:
        if not self._enabled():
            return
        try:
            sid = str(session_id or "").strip()
            text = response.strip() if isinstance(response, str) else ""
            inbound = self._inbound.pop(sid, None) if sid else None
            if not sid or not text or inbound is None:
                return
            now_ms = int(time.time() * 1000)
            event = {
                "schema_version": 1,
                "id": f"evt_{now_ms}_{uuid.uuid4().hex[:12]}",
                "turn_id": f"turn_{now_ms}_{uuid.uuid4().hex[:8]}",
                "turn_id_source": "synthesized",
                "at": _iso_now(),
                "scene": "group" if inbound["group_id"] else "private",
                "context": inbound["group_id"] or sid,
                "participants": [inbound["nickname"] or "对方", "角色"],
                "speaker_id": inbound["user_id"],
                "speaker_is_owner": inbound["is_owner"],
                "happened": inbound["text"],
                "my_action": f"回复：{_sanitize(text)}",
                "evidence": {
                    "session": sid,
                    "message_ids": [mid for mid in (inbound["message_id"], reply_message_id) if mid],
                },
                "privacy": {"sanitized": True, "redacted_fields": []},
            }
            path = self._paths["events"]
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001
            self.ctx.logger.warning("[implicit] 体验事件写入失败：%s", exc)

    # ------------------------------------------------------------ 核心调用

    def _llm_env(self):
        cfg = self.config.llm
        keys = {
            "IMPLICIT_LLM_BASE_URL": cfg.base_url,
            "IMPLICIT_LLM_API_KEY": cfg.api_key,
            "IMPLICIT_LLM_MODEL": cfg.model,
        }
        old = {key: os.environ.get(key) for key in keys}
        for key, value in keys.items():
            if value:
                os.environ[key] = str(value)
            else:
                os.environ.pop(key, None)
        return old

    def _restore_llm_env(self, old: dict[str, str | None]) -> None:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _run(self, func, args) -> tuple[int, str]:
        buf = io.StringIO()
        old = self._llm_env()
        try:
            with contextlib.redirect_stdout(buf):
                code = func(args)
        except Exception as exc:  # noqa: BLE001
            code, buf = 2, io.StringIO(f"[插件] 调用失败：{exc}")
        finally:
            self._restore_llm_env(old)
        output = buf.getvalue().strip()
        return int(code or 0), output

    async def _run_async(self, func, args) -> tuple[int, str]:
        return await asyncio.to_thread(self._run, func, args)

    def _build_args(self, days: int):
        return type("Args", (), {
            "events": str(self._paths["events"]),
            "knowledge": str(self._paths["knowledge"]),
            "out": str(self._paths["implicit"]),
            "days": days,
            "max_events": 400,
            "llm_fixture": None,
            "emit_experience": True,
            "dry_run": False,
            "now": None,
        })()

    def _detect_args(self, days: int):
        return type("Args", (), {
            "events": str(self._paths["events"]),
            "implicit": str(self._paths["implicit"]),
            "db": "",
            "days": days,
            "max_events": 400,
            "llm_fixture": None,
            "trigger_by": "event",
            "dry_run": False,
            "now": None,
        })()

    def _proposal_plugin_dir(self) -> Path:
        laputa = str(self.config.data.laputa_dir or "").strip()
        if laputa and (Path(laputa) / "proposal_store.py").is_file():
            return Path(laputa)
        return Path(__file__).resolve().parent

    def _proposal_store_file(self) -> str:
        laputa = str(self.config.data.laputa_dir or "").strip()
        if laputa and (Path(laputa) / "proposal_store.py").is_file():
            return "proposal_store.py"
        return PROPOSAL_STORE_FILE

    async def _auto_loop(self) -> None:
        interval = max(1, int(self.config.schedule.interval_hours or 24)) * 3600
        while not self._stopping:
            await asyncio.sleep(interval)
            if self._stopping or not self._enabled():
                continue
            code, output = await self._run_async(core.run_build, self._build_args(3))
            self.ctx.logger.info("[implicit] 定时 build 退出码=%s %s", code, output[:300])
            code, output = await self._run_async(core.run_detect, self._detect_args(3))
            self.ctx.logger.info("[implicit] 定时 detect 退出码=%s %s", code, output[:300])

    # ------------------------------------------------------------ /implicit 命令

    def _is_owner(self, kwargs: dict[str, Any]) -> bool:
        owner = str(self.config.plugin.owner_user_id or "").strip()
        if not owner:
            return False
        platform = str(kwargs.get("platform") or "")
        user_id = str(kwargs.get("user_id") or "")
        if platform and user_id:
            return user_id == owner
        message = kwargs.get("message")
        if isinstance(message, dict):
            info = message.get("message_info") or {}
            user = info.get("user_info") or {}
            return str(user.get("user_id") or "") == owner
        return False

    @Command(
        "implicit",
        description="内隐旁路：status / build / detect / list / awaken / approve / integrate / confirm / relabel",
        pattern=(
            r"^/implicit(?:\s+(?P<sub>\S+))?(?:\s+(?P<arg>\S+))?"
            r"(?:\s+(?P<rest>.*))?$"
        ),
        permission="operator",
    )
    async def handle_implicit_command(self, **kwargs) -> tuple[bool, str, int]:
        stream_id = kwargs.get("stream_id", "")
        matched = kwargs.get("matched_groups") or {}
        sub = (matched.get("sub") or "status").lower()
        arg = (matched.get("arg") or "").strip()
        rest = (matched.get("rest") or "").strip()

        async def reply(text: str, ok: bool = True) -> tuple[bool, str, int]:
            await self.ctx.send.text(text, stream_id)
            return ok, text[:120], 0 if ok else 1

        if sub == "status":
            counts = {}
            for key in ("events", "knowledge", "implicit"):
                path = self._paths[key]
                try:
                    counts[key] = sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
                except OSError:
                    counts[key] = 0
            return await reply(
                f"内隐旁路：events={counts['events']} knowledge={counts['knowledge']} "
                f"implicit={counts['implicit']}\n数据目录：{self._data_dir}\n"
                f"自动 build：{'开' if self.config.schedule.auto_build else '关'}"
            )

        if sub == "build":
            days = int(arg) if arg.isdigit() else 3
            code, output = await self._run_async(core.run_build, self._build_args(days))
            return await reply(f"build（{days} 天）退出码={code}\n{output[-1200:]}", code == 0)

        if sub == "detect":
            days = int(arg) if arg.isdigit() else 3
            code, output = await self._run_async(core.run_detect, self._detect_args(days))
            return await reply(f"detect（{days} 天）退出码={code}\n{output[-1200:]}", code == 0)

        if sub == "list":
            code, output = await self._run_async(
                core.run_list, type("Args", (), {"implicit": str(self._paths["implicit"])})()
            )
            return await reply(output[-1500:] or "（空）", code == 0)

        if sub in ("confirm", "relabel", "approve") and not self._is_owner(kwargs):
            return await reply("拒绝：只有主人（owner_user_id）能执行这个命令", ok=False)

        if sub == "confirm":
            if not arg:
                return await reply("用法：/implicit confirm <imp_id>", ok=False)
            code, output = await self._run_async(core.run_confirm, type("Args", (), {
                "implicit": str(self._paths["implicit"]), "implicit_id": arg,
                "operator": str(self.config.plugin.owner_role or "owner"), "yes": True,
                "reason": "QQ 命令 confirm", "override_same_context": False,
                "dry_run": False, "now": None,
            })())
            return await reply(output or f"confirm 退出码={code}", code == 0)

        if sub == "relabel":
            target = rest.strip() or arg
            if not arg or target not in core.PATTERN_TYPES:
                return await reply("用法：/implicit relabel <imp_id> <habit|emotional_conditioning>", ok=False)
            code, output = await self._run_async(core.run_relabel, type("Args", (), {
                "implicit": str(self._paths["implicit"]), "implicit_id": arg, "to": target,
                "operator": str(self.config.plugin.owner_role or "owner"), "yes": True,
                "reason": "QQ 命令 relabel", "dry_run": False, "now": None,
            })())
            return await reply(output or f"relabel 退出码={code}", code == 0)

        if sub == "awaken":
            code, output = await self._run_async(core.run_awaken, type("Args", (), {
                "implicit": str(self._paths["implicit"]),
                "plugin_dir": str(self._proposal_plugin_dir()),
                "plugin_data": str(self._data_dir),
                "proposal_data_dir": str(self._paths["proposals"].parent),
                "persona": PERSONA_ID, "db": "", "llm_fixture": None,
                "dry_run": False, "now": None,
                "proposal_store_file": self._proposal_store_file(),
                "owner_message_resolver": self._resolve_owner_message,
            })())
            return await reply(output[-1500:] or f"awaken 退出码={code}", code == 0)

        if sub == "approve":
            if not arg:
                return await reply("用法：/implicit approve <prop_id>", ok=False)
            # 提案链的根目录是 data_dir（= _paths["proposals"].parent），
            # 存储实现会在其下追加 proposals/<persona>/。
            path = self._paths["proposals"] / PERSONA_ID / f"{arg}.json"
            if not path.is_file():
                return await reply(f"找不到提案：{arg}", ok=False)
            proposal = json.loads(path.read_text(encoding="utf-8"))
            proposal["status"] = "approved"
            proposal["reviewed_by"] = str(self.config.plugin.owner_role or "owner")
            proposal["reviewed_at"] = _iso_now()
            proposal["applied_revision"] = int(proposal.get("applied_revision") or 1)
            path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")
            return await reply(f"提案 {arg} 已批准（本地记录，未修改任何人格文件）")

        if sub == "integrate":
            if not arg:
                return await reply("用法：/implicit integrate <prop_id>", ok=False)
            code, output = await self._run_async(core.run_integrate, type("Args", (), {
                "implicit": str(self._paths["implicit"]),
                "plugin_dir": str(self._proposal_plugin_dir()),
                "proposal_data_dir": str(self._paths["proposals"].parent),
                "persona": PERSONA_ID, "proposal_id": arg,
                "proposal_store_file": self._proposal_store_file(),
                "now": None,
            })())
            return await reply(output or f"integrate 退出码={code}", code == 0)

        return await reply(
            "用法：/implicit status|build [天]|detect [天]|list|awaken|approve <id>|"
            "integrate <id>|confirm <id>|relabel <id> <type>"
        )
