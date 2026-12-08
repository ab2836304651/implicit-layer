#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线全链路 demo：build → detect → awaken →（人工批准）→ integrate。

特点：
- 不需要模型端点（全部走 `--llm-fixture`）；
- 不需要任何聊天宿主运行时（事件是合成的，提案写本地 JSON）；
- 每一步都断言状态，失败即退出码 1。

用法：python demo/run_demo.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
SCRIPT = ROOT / "implicit_layer.py"
DEMO = ROOT / "demo"

NOW_BUILD = "2026-12-09T12:00:00+08:00"
NOW_DETECT = "2026-12-09T12:05:00+08:00"
NOW_AWAKEN = "2026-12-09T12:10:00+08:00"
NOW_INTEGRATE = "2026-12-09T12:15:00+08:00"

failures: list[str] = []


def run(args: list[str]) -> None:
    print("\n$ " + " ".join(str(a) for a in args))
    proc = subprocess.run(
        args, cwd=ROOT, text=True, encoding="utf-8", capture_output=True
    )
    if proc.stdout.strip():
        print(proc.stdout.rstrip())
    if proc.returncode != 0:
        if proc.stderr.strip():
            print(proc.stderr.rstrip())
        raise SystemExit(f"命令失败：退出码 {proc.returncode}")


def read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  PASS " if ok else "  FAIL ") + name + ("" if ok else f"  ← {detail}"))
    if not ok:
        failures.append(name)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="implicit-demo-") as tmp:
        tmp_path = Path(tmp)
        data = tmp_path / "data"
        host_data = tmp_path / "host_data"
        proposals = tmp_path / "proposals"
        data.mkdir()
        shutil.copytree(DEMO / "host_stub" / "data", host_data)
        shutil.copy(DEMO / "data" / "events.jsonl", data / "events.jsonl")
        shutil.copy(DEMO / "data" / "self_knowledge.jsonl", data / "self_knowledge.jsonl")
        sealed = data / "implicit_sealed.jsonl"

        # 1. 巩固链：体验流 → 内隐条目（封存，永不注入）
        run(
            [
                PY, str(SCRIPT), "build",
                "--events", str(data / "events.jsonl"),
                "--knowledge", str(data / "self_knowledge.jsonl"),
                "--out", str(sealed),
                "--days", "30",
                "--now", NOW_BUILD,
                "--llm-fixture", str(DEMO / "fixtures" / "build.json"),
            ]
        )
        records = read_jsonl(sealed)
        check("build 产出 1 条封存", len(records) == 1, str(len(records)))
        record = records[0]
        check("初始状态 sealed", record.get("status") == "sealed", str(record.get("status")))
        check("证据 3 条", len(record.get("source_events") or []) == 3)

        # 2. 触发检测：有人指出这个模式
        detect_fixture = tmp_path / "detect.json"
        detect_fixture.write_text(
            json.dumps(
                {
                    "hits": [
                        {
                            "implicit_id": record["id"],
                            "evt_id": "evt_demo_004",
                            "quote": "工具一报错就先找借口",
                            "reason": "主人直接指出工具报错时的第一反应",
                        }
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        run(
            [
                PY, str(SCRIPT), "detect",
                "--events", str(data / "events.jsonl"),
                "--implicit", str(sealed),
                "--days", "3",
                "--now", NOW_DETECT,
                "--trigger-by", "owner",
                "--llm-fixture", str(detect_fixture),
            ]
        )
        record = read_jsonl(sealed)[0]
        check("被说破 → surfaced", record.get("status") == "surfaced", str(record.get("status")))
        check("深刻度 deep（跨 16 天/3 事件/2 会话）",
              (record.get("depth") or {}).get("grade") == "deep",
              str(record.get("depth")))

        # 3. 觉察：生成承认句 + 叙事提案（不自动批准）
        run(
            [
                PY, str(SCRIPT), "awaken",
                "--implicit", str(sealed),
                "--plugin-dir", str(DEMO / "host_stub"),
                "--plugin-data", str(host_data),
                "--proposal-data-dir", str(proposals),
                "--llm-fixture", str(DEMO / "fixtures" / "awaken.json"),
                "--now", NOW_AWAKEN,
            ]
        )
        record = read_jsonl(sealed)[0]
        proposal_id = (record.get("awakening") or {}).get("proposal_id")
        check("awaken → awakened", record.get("status") == "awakened", str(record.get("status")))
        proposal_path = proposals / "proposals" / "default" / f"{proposal_id}.json"
        check("提案已写入", proposal_path.is_file(), str(proposal_path))
        proposal = json.loads(proposal_path.read_text(encoding="utf-8"))
        check("提案初始 pending", proposal.get("status") == "pending", str(proposal.get("status")))

        # 4. 人工批准（模拟宿主面板/命令；内隐层绝不自动发布）
        proposal["status"] = "approved"
        proposal["applied_revision"] = 1
        proposal["reviewed_by"] = "owner"
        proposal_path.write_text(
            json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("\n（模拟人工批准：提案 → approved，revision 1）")

        # 5. 和解：批准后标记 integrated
        run(
            [
                PY, str(SCRIPT), "integrate",
                "--implicit", str(sealed),
                "--plugin-dir", str(DEMO / "host_stub"),
                "--proposal-data-dir", str(proposals),
                "--proposal-id", proposal_id,
                "--now", NOW_INTEGRATE,
            ]
        )
        record = read_jsonl(sealed)[0]
        check("批准后 → integrated", record.get("status") == "integrated", str(record.get("status")))
        check("记录指向提案与 revision",
              (record.get("integration") or {}).get("revision") == 1,
              str(record.get("integration")))

    print()
    if failures:
        print(f"结果：FAIL={len(failures)} ← {failures}")
        return 1
    print("结果：demo 全链路 PASS（build → detect → awaken → approve → integrate）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
