#!/usr/bin/env python3
"""生成当日教案（先教后测）并打印开场卡。

用法：
    python scripts/lesson_plan.py build --date 2026-12-18
    python scripts/lesson_plan.py open  --date 2026-12-18
    python scripts/lesson_plan.py check --date 2026-12-18

设计要点：
- 教学时段是自由学习，不计入每日 60 分钟应试预算；
- 在线视频/文档只从 tutor/resource-index.json 取，索引缺失就写「待补」，绝不编造 URL；
- 教案落盘 .study/教案/<年>/<月>/<日>号教案.md，属于私人数据，不进 Git。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
TUTOR_SCRIPT = REPO_ROOT / "scripts" / "tutor.py"
RESOURCE_INDEX = REPO_ROOT / "tutor" / "resource-index.json"
DEFAULT_MINUTES = 60
ESSAY_MINUTES = 180
SKILL_LABEL = {
    "recognition": "综合识别",
    "application": "案例应用",
    "production": "论文产出",
}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _recommend(data_dir: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(TUTOR_SCRIPT), "--data-dir", str(data_dir), "recommend", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"tutor.py recommend 失败：{proc.stderr.strip()[:400]}")
    return json.loads(proc.stdout)


def _resources_for(topic_id: str, index: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in index.get("resources", [])
        if topic_id in item.get("topics", [])
    ]


def _plan_path(data_dir: Path, day: date) -> Path:
    return data_dir / "教案" / f"{day.year:04d}" / f"{day.month:02d}" / f"{day.day}号教案.md"


def _budget(payload: dict[str, Any], essay_day: bool) -> int:
    if essay_day:
        return ESSAY_MINUTES
    minutes = payload.get("profile", {}).get("daily_minutes")
    return int(minutes) if isinstance(minutes, int) and minutes > 0 else DEFAULT_MINUTES


def _pick(payload: dict[str, Any], essay_day: bool, top: int) -> list[dict[str, Any]]:
    if essay_day:
        pool = [i for i in payload.get("recommendations", []) if i.get("subject") == "essay"]
        return pool[:top]
    primary = [i for i in payload.get("recommendations", []) if i.get("subject") != "essay"]
    spare = [i for i in payload.get("recommendations", []) if i.get("subject") == "essay"]
    picks = primary[:top]
    picks += spare[: max(0, top - len(picks))]
    return picks


def _render(
    day: date,
    payload: dict[str, Any],
    picks: list[dict[str, Any]],
    index: dict[str, Any],
    essay_day: bool,
) -> str:
    minutes = _budget(payload, essay_day)
    lines: list[str] = [f"# {day.isoformat()} 教案（先教后测）", ""]
    lines.append("## 1. 今日定位")
    lines.append("")
    lines.append(f"- 距考试：**{payload.get('days_to_exam', '?')} 天**；应试预算：**{minutes} 分钟**"
                 + ("（论文日）" if essay_day else ""))
    lines.append("- 教学时段为自由学习，**不计入**上述应试预算。")
    lines.append("- 记忆队列依据：`tutor.py recommend`（按到期复习、错题、未测量科目排序）")
    lines.append("")
    lines.append("## 2. 教学时段（自由学习，不计时）")
    lines.append("")
    for number, item in enumerate(picks, 1):
        label = SKILL_LABEL.get(item.get("skill", ""), item.get("skill", ""))
        lines.append(f"### 知识点 {number}：{item.get('name')}（{label}，mastery {item.get('mastery')}）")
        lines.append("")
        lines.append(f"- 考点 ID：`{item.get('topic_id')}`")
        lines.append(f"- 为什么今天学：{item.get('reason', '—')}")
        materials = item.get("resources") or []
        if materials:
            lines.append("- 必看材料：")
            for material in materials:
                lines.append(f"  - `{material}`")
        else:
            lines.append("- 必看材料：（推荐结果未给材料，先按考点名在 `notes/` 检索）")
        found = _resources_for(item.get("topic_id", ""), index)
        videos = [r for r in found if r.get("kind") == "video"]
        docs = [r for r in found if r.get("kind") == "doc"]
        if videos:
            for video in videos:
                lines.append(f"- 在线视频：[{video['title']}]({video['url']})（{video.get('covers', '')}；"
                             f"核验 {video.get('last_verified', '?')}）")
        else:
            lines.append("- 在线视频：**待补**（资源索引暂无此考点，18:00 任务需先搜索并回写）")
        if docs:
            for doc in docs:
                lines.append(f"- 在线文档：[{doc['title']}]({doc['url']})（{doc.get('covers', '')}；"
                             f"核验 {doc.get('last_verified', '?')}）")
        else:
            lines.append("- 在线文档：**待补**")
        keywords: list[str] = []
        for entry in found:
            keywords.extend(entry.get("keywords") or [])
        if not keywords:
            keywords = [r.get("title", "") for r in found][:4] or [item.get("name", "")]
        lines.append(f"- 建议搜索关键字：{'、'.join(k for k in keywords if k)}")
        lines.append(f"- 自检：合上材料，用 3 句话答「{item.get('name')} 是什么、什么时候用、容易和什么混」。")
        est = sum(int(r.get("reading_minutes") or 0) for r in found) or 25
        lines.append(f"- 预计阅读量：约 {est} 分钟（自由支配）")
        lines.append("")
    lines.append("## 3. 巩固抽问（备课稿，不提前发答案）")
    lines.append("")
    for number in range(1, 3):
        name = picks[(number - 1) % len(picks)].get("name") if picks else "考点"
        lines.append(f"{number}. 用一句话说清「{name}」的判别标准，并举一个反例。")
    lines.append("")
    lines.append("## 4. 正式测验蓝图")
    lines.append("")
    lines.append("- 默认：10 单选 + 5 判断 + 3 简答")
    lines.append("- 时间不足裁剪顺序：先删简答 → 再删判断 → 单选保底 6 题")
    lines.append("- 题目来源：`exam-bank/` 条目或真题年份题号，逐题标出处")
    lines.append("")
    lines.append("## 5. 时间预算（应试）")
    lines.append("")
    lines.append("| 段 | 分钟 | 说明 |")
    lines.append("|---|---|---|")
    lines.append(f"| 巩固抽问 | 8 | 2–3 题 |")
    lines.append(f"| 正式测验 | {max(minutes - 20, 20)} | 按蓝图裁剪 |")
    lines.append(f"| 判分反馈 | 12 | 判分 + 记忆钩子 + 记档 |")
    lines.append("")
    lines.append("## 6. 风险备注")
    lines.append("")
    for item in picks:
        lines.append(f"- `{item.get('topic_id')}`：{item.get('reason', '—')}")
    lines.append("")
    return "\n".join(lines)


def cmd_build(args: argparse.Namespace) -> int:
    day = date.fromisoformat(args.date)
    data_dir = Path(args.data_dir)
    payload = _recommend(data_dir)
    index = _load_json(RESOURCE_INDEX)
    picks = _pick(payload, args.essay, args.top)
    if not picks:
        raise SystemExit("推荐结果为空：先跑 python scripts/tutor.py status 检查档案")
    text = _render(day, payload, picks, index, args.essay)
    target = _plan_path(data_dir, day)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    month_index = target.parent / "_index.json"
    entries = []
    if month_index.exists():
        try:
            entries = _load_json(month_index).get("days", [])
        except json.JSONDecodeError:
            entries = []
    entries = [e for e in entries if e.get("date") != day.isoformat()]
    entries.append(
        {
            "date": day.isoformat(),
            "file": target.name,
            "topics": [p.get("topic_id") for p in picks],
            "minutes": _budget(payload, args.essay),
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
    )
    entries.sort(key=lambda e: e.get("date", ""))
    month_index.write_text(
        json.dumps({"schema_version": 1, "days": entries}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"已生成教案：{target}")
    return 0


def cmd_open(args: argparse.Namespace) -> int:
    day = date.fromisoformat(args.date)
    data_dir = Path(args.data_dir)
    payload = _recommend(data_dir)
    index = _load_json(RESOURCE_INDEX)
    picks = _pick(payload, args.essay, args.top)
    now = datetime.now().astimezone()
    names = "、".join(p.get("name", "") for p in picks)
    keywords: list[str] = []
    for item in picks:
        for entry in _resources_for(item.get("topic_id", ""), index):
            keywords += entry.get("keywords") or [entry.get("title", "")]
    minutes = _budget(payload, args.essay)
    print(f"[现在 {now:%H:%M}] 开始 {names} 学习")
    print(f"（教学时段，自由学习，不计入 {minutes} 分钟应试预算）")
    deduped = list(dict.fromkeys(k for k in keywords if k))
    print(f"建议搜索关键字：{'、'.join(deduped[:6]) or '按考点名检索 notes/'}")
    print(f"教案：{_plan_path(data_dir, day)}")
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    day = date.fromisoformat(args.date)
    data_dir = Path(args.data_dir)
    payload = _recommend(data_dir)
    index = _load_json(RESOURCE_INDEX)
    picks = _pick(payload, args.essay, args.top)
    problems: list[str] = []
    warnings: list[str] = []
    for item in picks:
        for material in item.get("resources") or []:
            path = REPO_ROOT / str(material).split(":")[0]
            if not path.exists():
                problems.append(f"材料缺失：{material}")
        found = _resources_for(item.get("topic_id", ""), index)
        if not found:
            warnings.append(f"资源待补：{item.get('topic_id')} 在 resource-index.json 中无条目")
        for entry in found:
            if not str(entry.get("url", "")).startswith("http"):
                problems.append(f"URL 非法：{entry.get('title')}")
    plan = _plan_path(data_dir, day)
    if not plan.exists():
        problems.append(f"教案未生成：{plan}")
    for warning in warnings:
        print(f"! {warning}")
    if problems:
        for problem in problems:
            print(f"- {problem}")
        return 1
    print(f"检查通过：{plan}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成/打开当日教案（先教后测）")
    parser.add_argument("command", choices=["build", "open", "check"])
    parser.add_argument("--date", default=date.today().isoformat())
    parser.add_argument("--data-dir", default=str(REPO_ROOT / ".study"))
    parser.add_argument("--essay", action="store_true", help="论文日：预算 180 分钟，只排论文主题")
    parser.add_argument("--top", type=int, default=3)
    args = parser.parse_args(argv)
    if args.command == "build":
        return cmd_build(args)
    if args.command == "open":
        return cmd_open(args)
    return cmd_check(args)


if __name__ == "__main__":
    raise SystemExit(main())
