# -*- coding: utf-8 -*-
"""内隐层插件内置的本地提案链：把叙事提案写成本地 JSON 文件。

它给「没装 qqq.laputa」的麦麦一个最小可用的提案落点：
- 如果装了 qqq.laputa，可在插件配置里把 `data.laputa_dir` 指过去复用它；
- 内隐层只构造「提案内容」，不直接改叙事文件，也不自己发布；
- 批准必须由人完成（宿主面板 / 命令），本模块不提供自动批准。

接口与 maibot 的 qqq_laputa/proposal_store.py 对齐：
    sha256_file(path) -> str
    build_proposal(**kwargs) -> dict
    write_proposal(data_dir, persona_id, proposal) -> Path
    find_proposal(data_dir, persona_id, proposal_id) -> (Path, dict)

换成别的宿主时，只要实现这四个函数即可（见 docs/host-contract.md）。
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

PROPOSAL_SCHEMA_VERSION = 1


def proposals_dir(data_dir: Path | str, persona_id: str) -> Path:
    return Path(data_dir) / "proposals" / persona_id


def proposal_path(data_dir: Path | str, persona_id: str, proposal_id: str) -> Path:
    return proposals_dir(data_dir, persona_id) / f"{proposal_id}.json"


def sha256_file(path: Path | str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_proposal(
    *,
    persona_id: str,
    kind: str,
    perspective: str,
    append_line: str,
    quote: str,
    quote_source: dict[str, Any],
    evidence: list[str],
    file_sha256_before: str,
    rationale: str | None = None,
    proposal_id: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """构造一条 pending 提案（不写盘）。"""
    now = datetime.now().astimezone()
    proposal: dict[str, Any] = {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "proposal_id": proposal_id
        or f"prop_{now.strftime('%Y%m%dT%H%M%S')}_{os.urandom(3).hex()}",
        "created_at": created_at or now.isoformat(timespec="seconds"),
        "persona_id": persona_id,
        "kind": kind,
        "perspective": perspective,
        "append_line": append_line,
        "quote": quote,
        "quote_source": quote_source,
        "evidence": evidence,
        "status": "pending",
        "applied_revision": None,
        "file_sha256_before": file_sha256_before,
    }
    if rationale:
        proposal["rationale"] = rationale
    return proposal


def write_proposal(
    data_dir: Path | str, persona_id: str, proposal: dict[str, Any]
) -> Path:
    path = proposal_path(data_dir, persona_id, proposal["proposal_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def find_proposal(
    data_dir: Path | str, persona_id: str, proposal_id: str
) -> tuple[Path, dict[str, Any]]:
    path = proposal_path(data_dir, persona_id, proposal_id)
    if not path.is_file():
        raise FileNotFoundError(proposal_id)
    return path, json.loads(path.read_text(encoding="utf-8"))


def list_proposals(data_dir: Path | str, persona_id: str) -> list[dict[str, Any]]:
    directory = proposals_dir(data_dir, persona_id)
    if not directory.is_dir():
        return []
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("prop_*.json"))
    ]
