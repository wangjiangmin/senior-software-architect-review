#!/usr/bin/env python3
"""Local, dependency-free progress engine for the pass-first exam tutor.

The AI coach owns the conversation; this script owns durable evidence.  It
stores learner data only in ``.study/`` (or an explicitly supplied data
directory) and never performs network requests.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator


SCHEMA_VERSION = 1
LOCK_TIMEOUT_SECONDS = 300.0
REPO_ROOT = Path(__file__).resolve().parents[1]
CURRICULUM_PATH = REPO_ROOT / "tutor" / "curriculum.json"
SUBJECTS = ("comprehensive", "case", "essay")
SKILLS = ("recognition", "application", "production")
WRONG_REASONS = {
    "knowledge_gap",
    "recall_failure",
    "concept_confusion",
    "misread",
    "calculation",
    "application",
    "missing_keyword",
    "weak_tradeoff",
    "weak_project_detail",
    "no_metric",
    "expression",
    "time_management",
    "careless",
    "guessed_correct",
}


class TutorError(RuntimeError):
    """A user-actionable state or input error."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_datetime(value: str | None) -> datetime:
    if not value:
        return datetime.now().astimezone()
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise TutorError(f"无效时间：{value!r}，请使用 ISO-8601 格式") from error
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise TutorError(f"无效日期：{value!r}，请使用 YYYY-MM-DD") from error


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def fsync_directory(directory: Path) -> None:
    """Persist directory metadata after an atomic replacement when supported."""

    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Validate elsewhere, then atomically replace a file in the same directory."""

    path.parent.mkdir(parents=True, exist_ok=True)
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        fsync_directory(path.parent)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def atomic_write_text(path: Path, content: str) -> None:
    atomic_write_bytes(path, content.encode("utf-8"))


def atomic_write_json(path: Path, value: Any) -> None:
    serialized = json_text(value)
    json.loads(serialized)
    atomic_write_text(path, serialized)


@contextmanager
def data_lock(data_dir: Path) -> Iterator[None]:
    """Serialize every read-modify-write cycle for one learner directory."""

    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / ".tutor.lock"
    with open(lock_path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            # msvcrt.LK_LOCK 只重试 10 次（约 10 秒）就抛
            # OSError: Resource deadlock avoided；并发作答时这一窗口太短。
            # 改成自管轮询，直到拿到锁或超时给出可读错误。
            deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TutorError(
                            f"等待 {lock_path.name} 超时：另一个进程长时间占用学习档案"
                        )
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def load_json(path: Path, label: str) -> Any:
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise TutorError(f"缺少{label}：{path}") from error
    if not content.strip():
        raise TutorError(f"{label}为空，拒绝静默覆盖：{path}")
    try:
        return json.loads(content)
    except json.JSONDecodeError as error:
        raise TutorError(f"{label}损坏或不是有效 JSON，拒绝静默覆盖：{path}") from error


def load_curriculum() -> dict[str, Any]:
    curriculum = load_json(CURRICULUM_PATH, "课程表")
    if not isinstance(curriculum, dict):
        raise TutorError("tutor/curriculum.json 顶层必须是对象")
    topics = curriculum.get("topics")
    if not isinstance(topics, list) or not topics:
        raise TutorError("tutor/curriculum.json 缺少 topics 数组")
    if curriculum.get("schema_version") != SCHEMA_VERSION:
        raise TutorError("课程表 schema_version 不受支持")

    seen: set[str] = set()
    for topic in topics:
        if not isinstance(topic, dict):
            raise TutorError("课程表包含无效考点")
        topic_id = topic.get("id")
        if not isinstance(topic_id, str) or not topic_id:
            raise TutorError("课程表包含无效考点")
        if topic_id in seen:
            raise TutorError(f"课程表考点 ID 重复：{topic_id}")
        seen.add(topic_id)
        facets = topic.get("facets")
        if facets is not None and (
            not isinstance(facets, list)
            or not any(
                isinstance(facet, str) and facet.strip() for facet in facets
            )
        ):
            raise TutorError(f"课程表考点 {topic_id} facets 无效")

    strategy = curriculum.get("strategy")
    groups = (strategy or {}).get("comprehensive_cold_start_groups") if isinstance(
        strategy, dict
    ) else None
    if groups is not None:
        if not isinstance(groups, list) or not all(
            isinstance(group, list) for group in groups
        ):
            raise TutorError("课程表 comprehensive_cold_start_groups 无效")
        grouped_ids: list[str] = []
        for group in groups:
            for topic_id in group:
                if not isinstance(topic_id, str):
                    raise TutorError("课程表 comprehensive_cold_start_groups 无效")
                grouped_ids.append(topic_id)
        if len(set(grouped_ids)) != len(grouped_ids):
            raise TutorError("课程表冷启动分组包含重复或未知考点 ID")
        if not set(grouped_ids).issubset(seen):
            raise TutorError("课程表冷启动分组包含重复或未知考点 ID")
    return curriculum


def topic_map(curriculum: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {topic["id"]: topic for topic in curriculum["topics"]}


def state_paths(data_dir: Path) -> dict[str, Path]:
    return {
        "profile": data_dir / "profile.json",
        "state": data_dir / "state.json",
        "attempts": data_dir / "attempts.jsonl",
        "dashboard": data_dir / "dashboard.md",
    }


def blank_subject() -> dict[str, Any]:
    return {
        "mock_scores": [],
        "latest_mock_score": None,
        "predicted_score": None,
        "lower_bound_score": None,
        "evidence_level": "cold_start",
        "last_practiced_at": None,
        "evidence_count": 0,
    }


def new_state(curriculum: dict[str, Any], created_at: str) -> dict[str, Any]:
    strategy = curriculum.get("strategy") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "strategy": {
            "pass_line": float(strategy.get("pass_line", 45)),
            "safe_target": float(strategy.get("safe_target", 52)),
            "case_tracks": ["C01.CASE_ATAM"],
            "essay_themes": [],
            "case_tracks_configured": False,
            "essay_themes_configured": False,
            "strategic_skips": {},
        },
        "subjects": {subject: blank_subject() for subject in SUBJECTS},
        "topics": {},
        "applied_attempt_ids": [],
        "created_at": created_at,
        "last_session_at": None,
    }


def require_number_or_none(value: Any, label: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TutorError(f"state.json {label} 必须是数字或 null")
    if not math.isfinite(float(value)):
        raise TutorError(f"state.json {label} 必须是数字或 null")


def validate_state(state: Any) -> dict[str, Any]:
    """Reject a damaged state document before anything derives from it."""

    if not isinstance(state, dict):
        raise TutorError("state.json 顶层必须是对象")
    if state.get("schema_version") != SCHEMA_VERSION:
        raise TutorError(
            f"state.json schema_version={state.get('schema_version')!r} 不受支持"
        )

    subjects = state.get("subjects")
    if not isinstance(subjects, dict) or any(
        not isinstance(subjects.get(subject), dict) for subject in SUBJECTS
    ):
        raise TutorError("state.json 缺少三科独立状态")

    topics = state.get("topics")
    if not isinstance(topics, dict):
        raise TutorError("state.json topics 必须是对象")

    strategy = state.get("strategy")
    if not isinstance(strategy, dict):
        raise TutorError("state.json strategy 必须是对象")
    for key in ("pass_line", "safe_target"):
        require_number_or_none(strategy.get(key), f"strategy.{key}")
    for key in ("case_tracks", "essay_themes"):
        values = strategy.get(key)
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise TutorError(f"state.json strategy.{key} 必须是字符串数组")
    for key in ("case_tracks_configured", "essay_themes_configured"):
        if not isinstance(strategy.get(key), bool):
            raise TutorError(f"state.json strategy.{key} 必须是布尔值")
    skips = strategy.get("strategic_skips")
    if not isinstance(skips, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in skips.items()
    ):
        raise TutorError("state.json strategy.strategic_skips 必须是字符串映射")

    applied_ids = state.get("applied_attempt_ids")
    if not isinstance(applied_ids, list) or not all(
        isinstance(value, str) and value for value in applied_ids
    ):
        raise TutorError("state.json applied_attempt_ids 必须是非空字符串数组")
    if len(applied_ids) != len(set(applied_ids)):
        raise TutorError("state.json applied_attempt_ids 存在重复")

    seen_mocks: set[str] = set()
    for subject_name in SUBJECTS:
        subject = subjects[subject_name]
        mocks = subject.get("mock_scores")
        if not isinstance(mocks, list):
            raise TutorError(f"state.json subjects.{subject_name}.mock_scores 必须是数组")
        if subject.get("evidence_level") not in ("cold_start", "low", "medium", "high"):
            raise TutorError(f"subjects.{subject_name}.evidence_level 无效")
        evidence_count = subject.get("evidence_count", 0)
        if isinstance(evidence_count, bool) or not isinstance(evidence_count, int):
            raise TutorError(f"subjects.{subject_name}.evidence_count 无效")
        if evidence_count < 0:
            raise TutorError(f"subjects.{subject_name}.evidence_count 无效")
        for key in ("latest_mock_score", "predicted_score", "lower_bound_score"):
            require_number_or_none(subject.get(key), f"subjects.{subject_name}.{key}")
        if subject.get("last_practiced_at") is not None:
            parse_datetime(subject["last_practiced_at"])
        for mock in mocks:
            if not isinstance(mock, dict):
                raise TutorError(f"subjects.{subject_name}.mock_scores 包含无效记录")
            mock_id = mock.get("mock_id")
            if not isinstance(mock_id, str) or not mock_id:
                raise TutorError(f"subjects.{subject_name}.mock_scores 包含无效记录")
            if mock_id in seen_mocks:
                raise TutorError(f"state.json 模考 ID 重复：{mock_id}")
            seen_mocks.add(mock_id)
            if not isinstance(mock.get("paper_id"), str) or not mock.get("paper_id"):
                raise TutorError(f"state.json 模考 {mock_id} 缺少 paper_id")
            if not isinstance(mock.get("at"), str) or not mock.get("at"):
                raise TutorError(f"state.json 模考 {mock_id} 无效")
            for key in ("score", "max_score", "score_75", "duration_minutes"):
                if not isinstance(mock.get(key), (int, float)) or isinstance(
                    mock.get(key), bool
                ):
                    raise TutorError(f"state.json 模考 {mock_id} 无效")
            if mock.get("complete") is not True:
                raise TutorError(f"state.json 模考 {mock_id} 不是完整证据")

    for topic_id, topic in topics.items():
        if not isinstance(topic, dict):
            raise TutorError("state.json topics 包含无效考点")
        mastery = topic.get("mastery")
        if not isinstance(mastery, dict):
            raise TutorError(f"state.json topics.{topic_id}.mastery 必须是对象")
        if topic.get("status") not in (
            "unseen",
            "learning",
            "fragile",
            "pass_ready",
        ):
            raise TutorError(f"state.json topics.{topic_id}.status 无效")
        for key in ("last_attempt_at", "next_review_at"):
            value = topic.get(key)
            if value is not None and not isinstance(value, str):
                raise TutorError(f"state.json topics.{topic_id}.{key} 无效")
        for skill, record in mastery.items():
            if skill not in SKILLS:
                raise TutorError(f"state.json topics.{topic_id} 包含无效能力维度")
            if not isinstance(record, dict):
                raise TutorError(f"state.json topics.{topic_id} 包含无效能力维度")
            count = record.get("attempt_count", 0)
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise TutorError(f"state.json topics.{topic_id}.{skill}.attempt_count 无效")
            for key in ("score_sum", "max_score_sum", "mastery"):
                value = record.get(key)
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill}.{key} 不是有限数"
                    )
                if not math.isfinite(float(value)):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill}.{key} 不是有限数"
                    )
            for key in ("attempted_items", "qualified_evidence", "successful_dates"):
                if not isinstance(record.get(key, []), list):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill}.{key} 必须是数组"
                    )
            attempted_items = record.get("attempted_items", [])
            if not all(
                isinstance(item, str) and item for item in attempted_items
            ):
                raise TutorError(f"state.json topics.{topic_id}.{skill}.attempted_items 无效")
            if len(attempted_items) != len(set(attempted_items)):
                raise TutorError(f"state.json topics.{topic_id}.{skill}.attempted_items 重复")
            for evidence in record.get("qualified_evidence", []):
                if not isinstance(evidence, dict):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill} 资格证据无效"
                    )
                for key in ("attempt_id", "item_id"):
                    if not isinstance(evidence.get(key), str) or not evidence.get(key):
                        raise TutorError(
                            f"state.json topics.{topic_id}.{skill} 资格证据无效"
                        )
                ratio = evidence.get("ratio")
                if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill} 资格比例无效"
                    )
            for successful_date in record.get("successful_dates", []):
                if not isinstance(successful_date, str):
                    raise TutorError(f"state.json topics.{topic_id}.{skill} 成功日期无效")
                try:
                    date.fromisoformat(successful_date)
                except ValueError as error:
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill} 成功日期无效"
                    ) from error
            counts = record.get("wrong_reason_counts", {})
            if not isinstance(counts, dict) or not all(
                isinstance(key, str) and isinstance(value, int)
                for key, value in counts.items()
            ):
                raise TutorError(
                    f"state.json topics.{topic_id}.{skill}.wrong_reason_counts 无效"
                )
            if record.get("regression_active") not in (None, True, False):
                raise TutorError(
                    f"state.json topics.{topic_id}.{skill}.regression_active 无效"
                )
            if record.get("regression_active"):
                if not isinstance(record.get("regressed_at"), str):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill} 缺少回退时间"
                    )
                if not isinstance(record.get("regressed_item_id"), str):
                    raise TutorError(
                        f"state.json topics.{topic_id}.{skill} 缺少回退题目"
                    )

    if state.get("last_session_at") is not None:
        if not isinstance(state.get("last_session_at"), str):
            raise TutorError("state.json last_session_at 无效")
    return state


def load_profile_and_state(
    data_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load the private profile/state pair and reconcile it with the event log.

    The append-only ``attempts.jsonl`` is the source of truth.  Before anything
    else can happen we:

    * quarantine protocol-invalid lines (never silently drop, never block),
    * replay events the state has not applied yet (write-ahead replay),
    * refuse to continue when the state claims evidence the log does not hold.
    """

    paths = state_paths(data_dir)
    profile = load_json(paths["profile"], "私人档案")
    state = load_json(paths["state"], "学习状态")
    if not isinstance(profile, dict):
        raise TutorError("profile.json 顶层必须是对象")
    if profile.get("schema_version") != SCHEMA_VERSION:
        raise TutorError("profile.json schema_version 不受支持")
    validate_state(state)

    if paths["attempts"].exists():
        kept, dropped, targets = repair_attempts_log(paths["attempts"])
        if dropped:
            message = (
                f"注意：attempts.jsonl 有 {dropped} 行不符合作答事件协议，"
                f"已移入隔离文件，主日志保留 {kept} 行；"
                "需用 tutor.py record 按协议字段重录。"
            )
            for target in targets:
                message += f"\n  隔离文件：{target}"
            print(message, file=sys.stderr)

    attempts = load_attempts(paths["attempts"])
    logged_ids = {event["attempt_id"] for event in attempts}
    applied_ids = set(state["applied_attempt_ids"])
    ghost_ids = sorted(applied_ids - logged_ids)
    if ghost_ids:
        raise TutorError(
            "状态包含证据日志中不存在的作答："
            + ", ".join(ghost_ids)
            + "；请运行 repair，以事件日志为准重建"
        )

    pending = [event for event in attempts if event["attempt_id"] not in applied_ids]
    if pending:
        curriculum = load_curriculum()
        for event in pending:
            apply_event_to_state(state, event, curriculum)
        save_state_bundle(data_dir, profile, state, backup=True)
    return profile, state


def load_attempts(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        raise TutorError(f"缺少作答证据日志：{path}")
    events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as error:
            raise TutorError(f"attempts.jsonl 第 {line_number} 行损坏，拒绝写入") from error
        if not isinstance(event, dict):
            raise TutorError(f"attempts.jsonl 第 {line_number} 行损坏，拒绝写入")
        attempt_id = event.get("attempt_id")
        if not isinstance(attempt_id, str):
            raise TutorError(f"attempts.jsonl 第 {line_number} 行缺少 attempt_id")
        if not attempt_id:
            raise TutorError(f"attempts.jsonl 第 {line_number} 行 attempt_id 为空")
        if attempt_id in seen_ids:
            raise TutorError(f"attempts.jsonl 存在重复 attempt_id：{attempt_id}")
        seen_ids.add(attempt_id)
        events.append(event)
    return events


def quarantine_bad_line(
    path: Path, line: str, line_number: int
) -> Path:
    """把一行不是合法作答事件的原始文本移到隔离文件，主日志永不因它停摆。

    约定（见 PROGRESS_PROTOCOL.md 第 5 节）：事件日志是只追加的事实来源，
    不可解析的行不能被静默丢弃，也不能阻断后续写入，只能复制到
    ``attempts.quarantine-<日期>.jsonl`` 后从主日志剔除，由教练按协议字段重录。
    """

    stamp = datetime.now().astimezone().strftime("%Y%m%d")
    target = path.with_name(f"{path.stem}.quarantine-{stamp}.jsonl")
    record = {
        "quarantined_at": now_iso(),
        "line_number": line_number,
        "raw": line,
    }
    with target.open("a", encoding="utf-8", newline="") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return target


def repair_attempts_log(path: Path) -> tuple[int, int, list[Path]]:
    """剔除非法行（先进隔离文件），返回 (保留行数, 隔离行数, 隔离文件列表)。"""

    kept: list[str] = []
    bad: list[tuple[int, str, str]] = []
    seen_ids: set[str] = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            bad.append((line_number, line, "不是合法 JSON"))
            continue
        if not isinstance(event, dict):
            bad.append((line_number, line, "不是合法 JSON"))
            continue
        attempt_id = event.get("attempt_id")
        if not isinstance(attempt_id, str):
            bad.append((line_number, line, "缺少 attempt_id"))
            continue
        if not attempt_id:
            bad.append((line_number, line, "attempt_id 为空"))
            continue
        if attempt_id in seen_ids:
            bad.append((line_number, line, f"重复 attempt_id：{attempt_id}"))
            continue
        seen_ids.add(attempt_id)
        kept.append(line)
    targets: list[Path] = []
    for line_number, line, _ in bad:
        targets.append(quarantine_bad_line(path, line, line_number))
    if bad:
        atomic_write_text(path, "\n".join(kept) + ("\n" if kept else ""))
    return len(kept), len(bad), sorted({str(target) for target in targets})


def write_attempts(path: Path, events: Iterable[dict[str, Any]]) -> None:
    content = "\n".join(
        json.dumps(event, ensure_ascii=False, sort_keys=True) for event in events
    )
    atomic_write_text(path, content + ("\n" if content else ""))


def subject_status(subject: dict[str, Any]) -> str:
    lower_bound = subject.get("lower_bound_score")
    if lower_bound is None:
        return "unmeasured"
    if lower_bound < 45:
        return "danger"
    if lower_bound < float(52):
        return "near"
    return "safe"


def status_payload(
    profile: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    safe_target = float((state.get("strategy") or {}).get("safe_target", 52))
    subjects: dict[str, Any] = {}
    for name in SUBJECTS:
        item = dict(state["subjects"][name])
        item["status"] = subject_status(item)
        subjects[name] = item
    return {
        "schema_version": SCHEMA_VERSION,
        "profile": profile,
        "strategy": state.get("strategy", {}),
        "subjects": subjects,
        "topics": state.get("topics", {}),
        "last_session_at": state.get("last_session_at"),
        "safe_target": safe_target,
    }


def render_dashboard(profile: dict[str, Any], state: dict[str, Any]) -> str:
    payload = status_payload(profile, state)
    lines = [
        "# 私人学习进度",
        "",
        "> 此文件位于 `.study/`，不得提交到公共仓库。",
        "",
        f"- 考试日期：{profile.get('exam_date') or '未设置'}",
        f"- 每日预算：{profile.get('daily_minutes', 0)} 分钟",
        f"- 最后学习：{payload.get('last_session_at') or '尚无有效作答'}",
        "",
        "## 三科过线状态",
        "",
        "| 科目 | 状态 | 最近模考 | 保守下界 | 证据 |",
        "|---|---|---:|---:|---|",
    ]
    labels = {"comprehensive": "综合", "case": "案例", "essay": "论文"}
    for name in SUBJECTS:
        item = payload["subjects"][name]
        lines.append(
            "| {label} | {status} | {latest} | {lower} | {evidence} |".format(
                label=labels[name],
                status=item.get("status"),
                latest=(
                    "—"
                    if item.get("latest_mock_score") is None
                    else f"{item['latest_mock_score']:g}"
                ),
                lower=(
                    "—"
                    if item.get("lower_bound_score") is None
                    else f"{item['lower_bound_score']:g}"
                ),
                evidence=item.get("evidence_level"),
            )
        )

    def dimension_status(skill: str) -> str:
        return skill

    lines.extend(["", "## 已产生证据的考点", ""])
    topics = payload.get("topics") or {}
    if not topics:
        lines.append("尚无有效作答，不能判断掌握度。")
    else:
        lines.append("| 考点 | 综合识别 | 案例应用 | 论文产出 | 整体 | 最近作答 | 下次复习 |")
        lines.append("|---|---|---|---|---|---|---|")
        for topic_id in sorted(topics):
            record = topics[topic_id]
            mastery = record.get("mastery", {})
            cells = []
            for skill in ("recognition", "application", "production"):
                skill_record = mastery.get(skill)
                if isinstance(skill_record, dict):
                    cells.append(
                        f"{dimension_status(skill)}:{skill_record.get('status', 'unseen')}"
                    )
                else:
                    cells.append("—")
            lines.append(
                f"| {topic_id} | " + " | ".join(cells) + " | "
                f"{record.get('status', 'learning')} | "
                f"{record.get('last_attempt_at') or '—'} | "
                f"{record.get('next_review_at') or '—'} |"
            )
    return "\n".join(lines) + "\n"


def save_state_bundle(
    data_dir: Path,
    profile: dict[str, Any],
    state: dict[str, Any],
    backup: bool = False,
) -> None:
    validate_state(state)
    paths = state_paths(data_dir)
    atomic_write_json(paths["state"], state)
    atomic_write_text(paths["dashboard"], render_dashboard(profile, state))
    if backup:
        atomic_write_json(paths["state"].with_name("state.json.bak"), state)


def new_skill_record() -> dict[str, Any]:
    return {
        "status": "unseen",
        "mastery": 0.0,
        "attempt_count": 0,
        "score_sum": 0.0,
        "max_score_sum": 0.0,
        "attempted_items": [],
        "qualified_evidence": [],
        "successful_dates": [],
        "wrong_reason_counts": {},
        "last_attempt_at": None,
        "next_review_at": None,
    }


def _raw_evidence_ratio(item: dict[str, Any]) -> float:
    """证据的原始得分率。

    落盘的 ``ratio`` 被四舍五入到 4 位；52/75 会存成 0.6933，恰好压线的作答
    因此判不过阈值。凡是要和阈值比较的地方都回到 score/max_score 计算。
    """

    maximum = float(item.get("max_score") or 0)
    if maximum > 0:
        return float(item.get("score") or 0) / maximum
    return float(item.get("ratio") or 0)


def skill_status(
    skill: str,
    record: dict[str, Any],
    safe_target: float,
    required_facets: Iterable[str] = (),
) -> str:
    """Derive one capability's stage from its evidence.

    The rules mirror PROGRESS_PROTOCOL.md section 4: enough independent items,
    spread over distinct days, covering every declared facet, and no active
    regression.  A single lucky hit is never mastery.
    """

    attempts = int(record.get("attempt_count", 0) or 0)
    if attempts <= 0:
        return "unseen"
    maximum = float(record.get("max_score_sum", 0) or 0)
    accuracy = float(record.get("score_sum", 0) or 0) / maximum if maximum else 0.0
    items = {
        item
        for item in record.get("attempted_items", [])
        if isinstance(item, str) and item
    }
    evidence = [
        item
        for item in record.get("qualified_evidence", [])
        if isinstance(item, dict) and isinstance(item.get("item_id"), str)
    ]
    unique_items = {item["item_id"] for item in evidence}
    if required_facets:
        required_facet_set = set(required_facets)
        covered_facets = {
            item.get("facet") for item in evidence if item.get("facet")
        }
        facets_satisfied = required_facet_set.issubset(covered_facets)
    else:
        facets_satisfied = True

    dates = sorted(set(record.get("successful_dates", []) or []))
    regressed_at = record.get("regressed_at") or ""
    regressed_item_id = record.get("regressed_item_id") or ""
    recovered = False
    if record.get("regression_active"):
        recovery_items = {
            item.get("item_id")
            for item in evidence
            if item.get("at", "") > regressed_at
            and item.get("item_id") != regressed_item_id
        }
        recovery_dates = {
            date_value
            for successful_date in dates
            if successful_date > regressed_at[:10]
            for date_value in [successful_date]
        }
        recovered = len(recovery_items) >= 2 and len(recovery_dates) >= 2
        if not recovered:
            return "fragile"

    if skill == "recognition":
        distinct_pair_is_spaced = False
        for index, first in enumerate(dates):
            for second in dates[index + 1:]:
                if (parse_datetime(second) - parse_datetime(first)).days >= 1:
                    distinct_pair_is_spaced = True
                    break
        if len(unique_items) >= 2 and distinct_pair_is_spaced:
            distinct_pair_is_spaced = any(
                (date.fromisoformat(second) - date.fromisoformat(first)).days >= 1
                for index, first in enumerate(dates)
                for second in dates[index + 1 :]
            )
        if (
            attempts >= 6
            and len(items) >= 6
            and len(unique_items) >= 6
            and len(dates) >= 2
            and distinct_pair_is_spaced
            and facets_satisfied
            and accuracy >= 0.75
            and not record.get("regression_active")
        ):
            return "pass_ready"
    elif skill == "application":
        qualified = sorted(
            {
                (item.get("item_id"), item.get("at", ""))
                for item in evidence
                if _raw_evidence_ratio(item) >= 0.6
            }
        )
        spaced = False
        for index, (first_item, first_at) in enumerate(qualified):
            for second_item, second_at in qualified[index + 1 :]:
                if first_item == second_item:
                    continue
                if abs(
                    (parse_datetime(second_at) - parse_datetime(first_at)).total_seconds()
                ) >= 48 * 3600:
                    spaced = True
                    break
        if len(qualified) >= 2 and spaced and facets_satisfied:
            return "pass_ready"
    elif skill == "production":
        threshold = max(0.6, min(0.75, safe_target / 75.0))
        for item in evidence:
            if item.get("mode") != "full_timed":
                continue
            if not item.get("complete"):
                continue
            if int(item.get("word_count") or 0) < 2500:
                continue
            if int(item.get("duration_seconds") or 0) <= 0:
                continue
            if float(item.get("max_score") or 0) != 75.0:
                continue
            # 证据里的 ratio 落盘时四舍五入到 4 位；52/75=0.69333… 会被存成
            # 0.6933，恰好压线安全线的作文反而判不过。这里回到原始分计算。
            if _raw_evidence_ratio(item) >= threshold:
                return "pass_ready"
    return "learning"


def refresh_topic_status(
    topic_record: dict[str, Any], required_skills: Iterable[str]
) -> None:
    mastery = topic_record.setdefault("mastery", {})
    statuses = []
    for skill in required_skills:
        record = mastery.get(skill)
        if not isinstance(record, dict):
            # 未测过的维度必须参与汇总：跳过会让「只练识别」的考点被抬成整体
            # pass_ready，违反 PROGRESS_PROTOCOL 第 4 节的维度隔离要求。
            statuses.append("unseen")
            continue
        statuses.append(record.get("status", "unseen"))
    if not statuses:
        overall = "unseen"
    elif all(status == "pass_ready" for status in statuses):
        overall = "pass_ready"
    elif any(status == "fragile" for status in statuses):
        overall = "fragile"
    elif all(status == "unseen" for status in statuses):
        overall = "unseen"
    elif all(status == "learning" for status in statuses):
        overall = "learning"
    else:
        overall = "learning"
    topic_record["status"] = overall
    dates = [
        record.get("next_review_at")
        for record in mastery.values()
        if isinstance(record, dict) and record.get("next_review_at")
    ]
    topic_record["next_review_at"] = min(dates) if dates else None


def cmd_init(args: argparse.Namespace) -> int:
    curriculum = load_curriculum()
    data_dir = Path(args.data_dir)
    private, privacy_message = privacy_check(data_dir)
    if not private:
        raise TutorError(f"拒绝在可能被 Git 跟踪的目录建档：{privacy_message}")
    paths = state_paths(data_dir)
    if paths["state"].exists() or paths["profile"].exists():
        load_profile_and_state(data_dir)
        print(f"私人学习档案已存在：{data_dir}（未做任何改动）")
        print(
            "如需修改考期、每日预算或背景，请运行："
            "python3 scripts/tutor.py profile --help"
        )
        return 0

    if args.daily_minutes is None:
        daily_minutes = 45
    else:
        daily_minutes = args.daily_minutes
    if not 0 < daily_minutes <= 1440:
        raise TutorError("daily-minutes 必须在 1–1440 之间")
    exam_date = parse_date(args.exam_date).isoformat() if args.exam_date else None
    created_at = now_iso()
    profile = {
        "schema_version": SCHEMA_VERSION,
        "exam_date": exam_date,
        "daily_minutes": daily_minutes,
        "timezone": datetime.now().astimezone().tzname(),
        "background": (args.background or "").strip(),
        "known_strengths": [],
        "known_weaknesses": [],
        "created_at": created_at,
    }
    state = new_state(curriculum, created_at)
    data_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(paths["profile"], profile)
    write_attempts(paths["attempts"], [])
    save_state_bundle(data_dir, profile, state, backup=True)
    print(f"已建立私人学习档案：{data_dir}")
    print("当前三科均为未测量；先做高频考点轻量诊断，不能编造进度。")
    return 0


def display_profile_value(value: Any) -> str:
    if value is None or value == "":
        return "未设置"
    return str(value)


def cmd_profile(args: argparse.Namespace) -> int:
    """Update only the profile fields the learner explicitly names.

    Exam date changes and daily-budget changes are normal maintenance events.
    This command rewrites ``profile.json`` (with a ``.bak`` copy) and refreshes
    ``dashboard.md``; it never touches ``state.json`` or ``attempts.jsonl``, so
    no learning evidence can be created or lost here.
    """

    data_dir = Path(args.data_dir)
    paths = state_paths(data_dir)
    if not paths["profile"].exists():
        raise TutorError(
            "私人学习档案不存在：请先运行 tutor.py init 建档；"
            "profile 只负责更新已有档案"
        )

    wants_exam_date = args.exam_date is not None
    wants_clear_exam_date = bool(getattr(args, "clear_exam_date", False))
    if wants_exam_date and wants_clear_exam_date:
        raise TutorError("--exam-date 与 --clear-exam-date 不能同时使用")
    if not any(
        (
            wants_exam_date,
            wants_clear_exam_date,
            args.daily_minutes is not None,
            args.background is not None,
        )
    ):
        raise TutorError(
            "至少提供一个要更新的字段：--exam-date / --clear-exam-date / "
            "--daily-minutes / --background"
        )

    # Validate everything before writing so a rejected value cannot leave a
    # half-updated profile behind.
    normalized_exam_date: str | None = None
    if wants_exam_date:
        normalized_exam_date = parse_date(args.exam_date).isoformat()
    if args.daily_minutes is not None and not 0 < args.daily_minutes <= 1440:
        raise TutorError("daily-minutes 必须在 1–1440 之间")

    profile, state = load_profile_and_state(data_dir)
    original_profile = dict(profile)
    changes: list[tuple[str, Any, Any]] = []

    if wants_exam_date or wants_clear_exam_date:
        target_exam_date = normalized_exam_date if wants_exam_date else None
        if profile.get("exam_date") != target_exam_date:
            changes.append(("exam_date", profile.get("exam_date"), target_exam_date))
            profile["exam_date"] = target_exam_date
    if args.daily_minutes is not None:
        if profile.get("daily_minutes") != args.daily_minutes:
            changes.append(
                ("daily_minutes", profile.get("daily_minutes"), args.daily_minutes)
            )
            profile["daily_minutes"] = args.daily_minutes
    if args.background is not None:
        background = args.background.strip()
        if profile.get("background") != background:
            changes.append(("background", profile.get("background"), background))
            profile["background"] = background

    if not changes:
        print("档案无需变更：提供的字段与当前值一致")
        return 0

    atomic_write_json(paths["profile"].with_name("profile.json.bak"), original_profile)
    atomic_write_json(paths["profile"], profile)
    atomic_write_text(paths["dashboard"], render_dashboard(profile, state))
    for field_name, old_value, new_value in changes:
        print(
            f"{field_name}：{display_profile_value(old_value)}"
            f" → {display_profile_value(new_value)}"
        )
    print(f"已更新私人学习档案：{data_dir}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    profile, state = load_profile_and_state(Path(args.data_dir))
    payload = status_payload(profile, state)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    print(f"考试日期：{profile.get('exam_date') or '未设置'}")
    print(f"每日预算：{profile.get('daily_minutes')} 分钟")
    labels = {"comprehensive": "综合", "case": "案例", "essay": "论文"}
    for subject in SUBJECTS:
        item = payload["subjects"][subject]
        latest = item.get("latest_mock_score")
        lower = item.get("lower_bound_score")
        print(
            f"- {labels[subject]}：{item.get('status')}；最近模考 "
            f"{'未测' if latest is None else f'{latest:g}'}；保守下界 "
            f"{'未测' if lower is None else f'{lower:g}'}；证据 "
            f"{item.get('evidence_level')}"
        )
    if not payload["topics"]:
        print("尚无有效作答记录，不能判断具体考点掌握度。")
    else:
        print(f"已有 {len(payload['topics'])} 个考点产生学习证据。")
    return 0


def choose_subject_for_skill(topic: dict[str, Any], skill: str) -> str:
    preferred = {"recognition": "comprehensive", "application": "case", "production": "essay"}
    subjects = topic.get("subjects", [])
    preferred_subject = preferred.get(skill, "comprehensive")
    if preferred_subject in subjects:
        return preferred_subject
    return subjects[0]


def validate_record_event(event: dict[str, Any], curriculum: dict[str, Any]) -> None:
    topics = topic_map(curriculum)
    topic_id = event.get("topic_id")
    topic = topics.get(topic_id)
    if topic is None:
        raise TutorError(f"未知稳定考点 ID：{topic_id}")
    attempt_id = event.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise TutorError("attempt-id 必须是非空字符串")
    skill = event.get("skill")
    if skill not in topic.get("skills", []):
        raise TutorError(f"{topic_id} 不支持能力维度 {skill}")
    facets = topic.get("facets") or []
    if facets:
        facet = event.get("facet")
        if skill in ("recognition", "application") and not facet:
            raise TutorError(
                f"{topic_id} 必须用 --facet 标明子主题："
                + ", ".join(sorted(facets))
            )
        if facet and facet not in facets:
            raise TutorError(f"{topic_id} 不支持 facet {facet}")
    item_id = event.get("item_id")
    if not isinstance(item_id, str) or not item_id.strip():
        raise TutorError("item-id 必填，且必须稳定标识一道独立题目")
    score = event.get("score")
    maximum = event.get("max_score")
    for value in (score, maximum):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TutorError("score 必须在 0 到 max-score 之间，且 max-score > 0")
        if not math.isfinite(float(value)):
            raise TutorError("score 必须在 0 到 max-score 之间，且 max-score > 0")
    if maximum <= 0 or score < 0 or score > maximum:
        raise TutorError("score 必须在 0 到 max-score 之间，且 max-score > 0")
    subject = event.get("subject")
    if subject not in SUBJECTS:
        raise TutorError(f"考点 {topic_id} 不属于科目 {subject}")
    if subject not in topic.get("subjects", []):
        raise TutorError(f"考点 {topic_id} 不属于科目 {subject}")
    confidence = event.get("confidence")
    if confidence not in ("guess", "unsure", "sure"):
        raise TutorError("confidence 无效")
    mode = event.get("mode")
    if mode not in ("diagnostic", "practice", "review", "mock", "full_timed"):
        raise TutorError("mode 无效")
    if mode == "full_timed" and skill != "production":
        raise TutorError("full_timed 仅用于完整论文，整科模考请使用 mock 命令")
    source_type = event.get("source_type")
    if source_type not in (
        "official_outline",
        "real",
        "recalled_real",
        "self_authored",
        "simulation",
    ):
        raise TutorError("source_type 无效")
    duration = event.get("duration_seconds")
    if duration is not None:
        if isinstance(duration, bool) or not isinstance(duration, int) or duration <= 0:
            raise TutorError("duration-seconds 必须是正整数")
    word_count = event.get("word_count")
    if word_count is not None:
        if isinstance(word_count, bool) or not isinstance(word_count, int) or word_count < 0:
            raise TutorError("word-count 必须是非负整数")
    at = event.get("at")
    if not isinstance(at, str) or not parse_datetime(at):
        raise TutorError("at 无效")
    reasons = event.get("wrong_reasons") or []
    if not isinstance(reasons, list):
        raise TutorError("wrong_reasons 必须是数组")
    invalid_reasons = sorted(set(reasons) - WRONG_REASONS)
    if invalid_reasons:
        raise TutorError("未知错因：" + ", ".join(invalid_reasons))
    if mode == "full_timed":
        if event.get("complete") is not True:
            raise TutorError("完整限时论文必须显式传入 --complete")
        if duration is None or duration <= 0:
            raise TutorError("完整限时论文必须记录正整数 duration-seconds")
        if word_count is None or word_count < 2500:
            raise TutorError("完整限时论文必须达到 2500 字并记录 word-count")
        if float(maximum) != 75.0:
            raise TutorError("完整限时论文必须按官方 75 分制记录")


def apply_record_event(
    state: dict[str, Any], event: dict[str, Any], curriculum: dict[str, Any]
) -> dict[str, Any]:
    validate_record_event(event, curriculum)
    attempt_id = event["attempt_id"]
    applied = state.setdefault("applied_attempt_ids", [])
    if attempt_id in applied:
        return {"already_applied": True}
    topic = topic_map(curriculum)[event["topic_id"]]
    attempted_at = parse_datetime(event["at"])
    attempted_iso = attempted_at.isoformat(timespec="seconds")
    attempted_date = attempted_at.date()
    score = float(event["score"])
    maximum = float(event["max_score"])
    ratio = score / maximum if maximum else 0.0
    skill = event["skill"]
    subject = event["subject"]

    topic_record = state["topics"].setdefault(
        event["topic_id"],
        {
            "topic_id": event["topic_id"],
            "name": topic.get("name"),
            "status": "unseen",
            "required_skills": list(topic.get("skills", [])),
            "mastery": {},
            "wrong_reason_counts": {},
            "last_attempt_at": None,
            "next_review_at": None,
        },
    )
    record = topic_record["mastery"].setdefault(skill, new_skill_record())
    previous_status = record.get("status", "unseen")
    attempted_items = record.setdefault("attempted_items", [])
    if event["item_id"] not in attempted_items:
        attempted_items.append(event["item_id"])
    record["attempt_count"] = int(record.get("attempt_count", 0)) + 1
    record["score_sum"] = round(float(record.get("score_sum", 0.0)) + score, 4)
    record["max_score_sum"] = round(
        float(record.get("max_score_sum", 0.0)) + maximum, 4
    )
    record["last_attempt_at"] = attempted_iso
    previous_last = topic_record.get("last_attempt_at") or ""
    is_latest = attempted_iso >= previous_last

    # 一次作答能否作为该维度的“真实考核”。论文维度只认限时完整作文：
    # 提纲/摘要/段落练习既不能抬高状态，也不能把已通过的论文能力判成回归。
    is_dimension_check = (
        event.get("confidence") != "guess"
        and (skill != "production" or event.get("mode") == "full_timed")
    )
    is_mastery_assessment = is_dimension_check and ratio >= 0.6
    safe_target = float(state.get("strategy", {}).get("safe_target", 52))
    threshold = (
        0.8 if skill == "recognition" else 0.6 if skill == "application" else max(0.6, min(0.75, safe_target / 75))
    )
    qualifies = is_mastery_assessment and ratio >= threshold
    if qualifies:
        evidence = record.setdefault("qualified_evidence", [])
        evidence.append(
            {
                "attempt_id": attempt_id,
                "item_id": event["item_id"],
                "facet": event.get("facet"),
                "at": attempted_iso,
                "score": score,
                "max_score": maximum,
                "ratio": round(ratio, 4),
                "mode": event.get("mode"),
                "complete": bool(event.get("complete")),
                "duration_seconds": event.get("duration_seconds"),
                "word_count": event.get("word_count"),
            }
        )
        dates = record.setdefault("successful_dates", [])
        if attempted_date.isoformat() not in dates:
            dates.append(attempted_date.isoformat())
            dates.sort()

    if event.get("mode") == "full_timed":
        record["full_timed_count"] = int(record.get("full_timed_count", 0)) + 1

    reasons = event.get("wrong_reasons") or []
    if reasons:
        counts = record.setdefault("wrong_reason_counts", {})
        for reason in reasons:
            counts[reason] = int(counts.get(reason, 0)) + 1
        topic_counts = topic_record.setdefault("wrong_reason_counts", {})
        for reason in reasons:
            topic_counts[reason] = int(topic_counts.get(reason, 0)) + 1

    required_facets = topic.get("facets") or []
    new_status = skill_status(skill, record, safe_target, required_facets)
    if previous_status == "pass_ready" and new_status == "learning":
        new_status = "pass_ready"
    if previous_status == "pass_ready" and is_dimension_check and not qualifies and is_latest:
        record["regression_active"] = True
        record["regressed_at"] = attempted_iso
        record["regressed_item_id"] = event["item_id"]
        new_status = "fragile"
    elif record.get("regression_active") and new_status == "pass_ready":
        record["regression_active"] = False
    if new_status == "pass_ready" and previous_status != "pass_ready":
        record["ever_pass_ready"] = True
    record["status"] = new_status

    accuracy = (
        float(record["score_sum"]) / float(record["max_score_sum"])
        if float(record["max_score_sum"])
        else 0.0
    )
    evidence_target = 6 if skill == "recognition" else 2 if skill == "application" else 1
    evidence_factor = min(
        1.0, len({item["item_id"] for item in record.get("qualified_evidence", [])}) / evidence_target
    )
    if new_status == "pass_ready":
        interval_days = 14
    elif new_status == "fragile":
        interval_days = 1
    elif ratio < 0.6:
        interval_days = 1
    elif evidence_factor >= 1.0 or accuracy >= 0.8:
        interval_days = 3
    else:
        interval_days = 2
    if qualifies and new_status != "fragile":
        interval_days = min(30, max(interval_days, 3))
    next_review = (attempted_date + timedelta(days=interval_days)).isoformat()
    if is_dimension_check or not record.get("next_review_at"):
        record["next_review_at"] = next_review
    else:
        # 提纲/段落这类非考核练习不改变复习排期，避免把已通过论文的
        # 复核日期推后或提前。
        next_review = str(record["next_review_at"])

    topic_last = topic_record.get("last_attempt_at") or ""
    if attempted_iso >= topic_last:
        topic_record["last_attempt_at"] = attempted_iso
    refresh_topic_status(topic_record, topic.get("skills", []))
    if is_latest:
        record["latest_ratio"] = round(ratio, 4)
        record["latest_confidence"] = event.get("confidence")

    subject_state = state["subjects"][subject]
    subject_last = subject_state.get("last_practiced_at") or ""
    if attempted_iso >= subject_last:
        subject_state["last_practiced_at"] = attempted_iso
    subject_state["evidence_count"] = int(subject_state.get("evidence_count", 0)) + 1
    session_last = state.get("last_session_at") or ""
    if attempted_iso >= session_last:
        state["last_session_at"] = attempted_iso
    applied.append(attempt_id)
    return {
        "already_applied": False,
        "topic_status": new_status,
        "next_review_at": next_review,
    }


def events_conflict(
    existing: dict[str, Any], candidate: dict[str, Any], compare_at: bool = False
) -> bool:
    keys = (
        "event_type",
        "topic_id",
        "item_id",
        "facet",
        "subject",
        "skill",
        "mode",
        "score",
        "max_score",
        "duration_seconds",
        "word_count",
        "complete",
        "confidence",
        "wrong_reasons",
        "source_type",
        "source",
        "question_id",
        "selected_answer",
        "correct_answer",
    )
    if any(existing.get(key) != candidate.get(key) for key in keys):
        return True
    if compare_at and existing.get("at") != candidate.get("at"):
        return True
    return False


def cmd_record(args: argparse.Namespace) -> int:
    curriculum = load_curriculum()
    topics = topic_map(curriculum)
    topic = topics.get(args.topic)
    if topic is None:
        raise TutorError(f"未知稳定考点 ID：{args.topic}")
    subject = args.subject or choose_subject_for_skill(topic, args.skill)
    event = {
        "attempt_id": args.attempt_id,
        "event_type": "practice",
        "topic_id": args.topic,
        "item_id": args.item_id,
        "facet": args.facet,
        "at": parse_datetime(args.at).isoformat(timespec="seconds"),
        "subject": subject,
        "skill": args.skill,
        "mode": args.mode,
        "score": args.score,
        "max_score": args.max_score,
        "duration_seconds": args.duration_seconds,
        "word_count": args.word_count,
        "complete": args.complete,
        "confidence": args.confidence,
        "wrong_reasons": args.wrong_reason or [],
        "source_type": args.source_type,
        "source": args.source,
        "feedback_seen": False,
    }
    validate_record_event(event, curriculum)
    profile, state = load_profile_and_state(Path(args.data_dir))
    paths = state_paths(Path(args.data_dir))
    attempts = load_attempts(paths["attempts"])
    existing = next(
        (item for item in attempts if item["attempt_id"] == args.attempt_id), None
    )
    if existing is not None:
        if events_conflict(existing, event, compare_at=bool(args.at)):
            raise TutorError(f"attempt-id {args.attempt_id} 与已记录内容冲突")
        print(f"作答 {args.attempt_id} 已记录，本次幂等跳过。")
        return 0

    # attempts.jsonl is the write-ahead source of truth. If the process stops
    # after this replacement, the next command replays the pending event.
    write_attempts(paths["attempts"], [*attempts, event])
    result = apply_record_event(state, event, curriculum)
    save_state_bundle(Path(args.data_dir), profile, state, backup=True)
    print(
        f"已记录 {args.attempt_id}：{args.topic}/{args.skill} "
        f"{args.score:g}/{args.max_score:g}，状态 {result['topic_status']}，"
        f"下次复习 {result['next_review_at']}。"
    )
    return 0


def recompute_mock_summary(subject: dict[str, Any]) -> None:
    scores = [float(item["score_75"]) for item in subject["mock_scores"][-3:]]
    count = len(subject["mock_scores"])
    latest = scores[-1]
    if count == 1:
        predicted = latest
        lower = max(0.0, latest - 5.0)
    elif count == 2:
        predicted = statistics.mean(scores)
        lower = min(scores) - 1
    else:
        predicted = statistics.median(scores)
        lower = min(scores) - 3
    subject["latest_mock_score"] = round(latest, 1)
    subject["predicted_score"] = round(predicted, 1)
    subject["lower_bound_score"] = round(max(0.0, lower), 1)
    subject["evidence_level"] = "low" if count == 1 else "medium" if count == 2 else "high"


def validate_mock_event(event: dict[str, Any]) -> None:
    score = event.get("score")
    maximum = event.get("max_score")
    for value in (score, maximum):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TutorError("score 必须在 0 到 max-score 之间，且 max-score > 0")
        if not math.isfinite(float(value)):
            raise TutorError("score 必须在 0 到 max-score 之间，且 max-score > 0")
    if maximum <= 0 or score < 0 or score > maximum:
        raise TutorError("score 必须在 0 到 max-score 之间，且 max-score > 0")
    if float(maximum) != 75.0:
        raise TutorError("完整模考必须按官方 75 分制记录，不能把小测归一化成模考")
    if event.get("complete") is not True:
        raise TutorError("只有完整完成的同科试卷才能作为模考证据")
    duration = event.get("duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration <= 0:
        raise TutorError("duration-minutes 必须大于 0")
    if event.get("subject") not in SUBJECTS:
        raise TutorError("模考科目无效")
    attempt_id = event.get("attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id.strip():
        raise TutorError("mock-id 必填")
    item_id = event.get("item_id")
    if not isinstance(item_id, str) or not item_id.strip():
        raise TutorError("paper-id 必填")
    if event.get("source_type") not in ("real", "recalled_real", "self_authored", "simulation"):
        raise TutorError("模考 source_type 无效")
    parse_datetime(event.get("at"))


def apply_mock_event(state: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    validate_mock_event(event)
    attempt_id = event["attempt_id"]
    applied = state.setdefault("applied_attempt_ids", [])
    if attempt_id in applied:
        return {"already_applied": True}
    measured_at = parse_datetime(event["at"]).isoformat(timespec="seconds")
    subject_name = event["subject"]
    score = float(event["score"])
    maximum = float(event["max_score"])
    score_75 = round(score / maximum * 75.0, 1)
    subject = state["subjects"][subject_name]
    previous_last = subject.get("last_practiced_at") or ""
    previous_session = state.get("last_session_at") or ""

    mocks = subject.setdefault("mock_scores", [])
    mocks.append(
        {
            "mock_id": attempt_id,
            "paper_id": event["item_id"],
            "at": measured_at,
            "score": score,
            "max_score": maximum,
            "score_75": score_75,
            "duration_minutes": int(round(float(event["duration_seconds"]) / 60)),
            "complete": True,
        }
    )
    mocks.sort(key=lambda item: item["at"])
    recompute_mock_summary(subject)
    if measured_at >= previous_last:
        subject["last_practiced_at"] = measured_at
    subject["evidence_count"] = int(subject.get("evidence_count", 0)) + 1
    if measured_at >= previous_session:
        state["last_session_at"] = measured_at
    applied.append(attempt_id)
    return {
        "already_applied": False,
        "lower_bound_score": subject.get("lower_bound_score"),
        "evidence_level": subject.get("evidence_level"),
    }


def apply_event_to_state(
    state: dict[str, Any], event: dict[str, Any], curriculum: dict[str, Any]
) -> dict[str, Any]:
    if event.get("event_type") == "mock" or event.get("mode") == "full_mock":
        return apply_mock_event(state, event)
    return apply_record_event(state, event, curriculum)


def cmd_mock(args: argparse.Namespace) -> int:
    duration_minutes = args.duration_minutes
    if (
        isinstance(duration_minutes, bool)
        or not isinstance(duration_minutes, (int, float))
        or not math.isfinite(float(duration_minutes))
        or duration_minutes <= 0
    ):
        raise TutorError("duration-minutes 必须是大于 0 的有限数")
    measured_at = parse_datetime(args.at).isoformat(timespec="seconds")
    event = {
        "attempt_id": args.mock_id,
        "event_type": "mock",
        "topic_id": None,
        "item_id": args.paper_id,
        "at": measured_at,
        "subject": args.subject,
        "skill": {
            "comprehensive": "recognition",
            "case": "application",
            "essay": "production",
        }[args.subject],
        "mode": "full_mock",
        "score": args.score,
        "max_score": args.max_score,
        "duration_seconds": int(round(float(duration_minutes) * 60)),
        "word_count": None,
        "confidence": "sure",
        "wrong_reasons": [],
        "source_type": args.source_type,
        "source": args.source,
        "complete": bool(args.complete),
        "feedback_seen": False,
    }
    validate_mock_event(event)
    profile, state = load_profile_and_state(Path(args.data_dir))
    paths = state_paths(Path(args.data_dir))
    attempts = load_attempts(paths["attempts"])
    logged_event = next(
        (item for item in attempts if item["attempt_id"] == args.mock_id), None
    )
    if logged_event is not None:
        if events_conflict(logged_event, event, compare_at=bool(args.at)):
            raise TutorError(f"mock-id {args.mock_id} 与已记录内容冲突")
        print(f"模考 {args.mock_id} 已记录，本次幂等跳过。")
        return 0
    write_attempts(paths["attempts"], [*attempts, event])
    result = apply_mock_event(state, event)
    save_state_bundle(Path(args.data_dir), profile, state, backup=True)
    print(
        f"已记录模考 {args.mock_id}：{args.subject} "
        f"{args.score:g}/{args.max_score:g}；保守下界 "
        f"{result['lower_bound_score']}/75，证据 {result['evidence_level']}。"
    )
    return 0


def subject_allocations(state: dict[str, Any], today: date) -> dict[str, float]:
    safe_target = float(state.get("strategy", {}).get("safe_target", 52))
    any_practice = any(
        state["subjects"][subject].get("last_practiced_at") for subject in SUBJECTS
    )
    raw: dict[str, float] = {}
    for subject in SUBJECTS:
        subject_state = state["subjects"][subject]
        lower = subject_state.get("lower_bound_score")
        if lower is None:
            evidence_count = int(subject_state.get("evidence_count", 0))
            raw[subject] = 1.2 + 0.4 / (1 + evidence_count)
        else:
            raw[subject] = max(0.2, min(2.0, (safe_target - float(lower)) / 10 + 0.2))
        last_practiced = subject_state.get("last_practiced_at")
        if any_practice and not last_practiced:
            raw[subject] += 0.3
        elif last_practiced:
            age_days = max(0, (today - parse_datetime(last_practiced).date()).days)
            if age_days >= 3:
                raw[subject] += 0.2
    total = sum(raw.values())
    return {subject: round(raw[subject] / total, 4) for subject in SUBJECTS}


def topic_mastery(state: dict[str, Any], topic_id: str, skill: str) -> float:
    record = state.get("topics", {}).get(topic_id)
    if not isinstance(record, dict):
        return 0.0
    skill_record = record.get("mastery", {}).get(skill)
    if not isinstance(skill_record, dict):
        return 0.0
    if skill_record.get("status") == "pass_ready":
        return 1.0
    return float(skill_record.get("mastery", 0.0) or 0.0)


def select_target_subject(state: dict[str, Any], allocations: dict[str, float]) -> str:
    critical = [
        subject
        for subject in SUBJECTS
        if state["subjects"][subject].get("lower_bound_score") is None
        or float(state["subjects"][subject]["lower_bound_score"]) < 45
    ]
    candidates = critical or list(SUBJECTS)
    return max(candidates, key=lambda subject: (allocations[subject], -SUBJECTS.index(subject)))


def select_maintenance_subject(
    state: dict[str, Any], target_subject: str, today: date
) -> str | None:
    overdue: list[tuple[int, str]] = []
    for subject in SUBJECTS:
        if subject == target_subject:
            continue
        last_practiced = state["subjects"][subject].get("last_practiced_at")
        if not last_practiced:
            continue
        age_days = max(0, (today - parse_datetime(last_practiced).date()).days)
        if age_days >= 1:
            overdue.append((age_days, subject))
    if not overdue:
        return None
    return max(overdue, key=lambda item: (item[0], -SUBJECTS.index(item[1])))[1]


def cmd_configure(args: argparse.Namespace) -> int:
    if not any(
        (
            args.case_track,
            args.essay_theme,
            args.skip_topic,
            args.unskip_topic,
        )
    ):
        raise TutorError(
            "至少提供路线选项或 --skip-topic TOPIC=原因 / --unskip-topic TOPIC"
        )
    curriculum = load_curriculum()
    topics = topic_map(curriculum)
    profile, state = load_profile_and_state(Path(args.data_dir))
    strategy = state.setdefault("strategy", {})

    if args.case_track:
        tracks = list(dict.fromkeys(args.case_track))
        if not 1 <= len(tracks) <= 3:
            raise TutorError("案例主赛道请选择 1–3 个")
        invalid = [
            topic_id
            for topic_id in tracks
            if topic_id not in topics or "case" not in topics[topic_id].get("subjects", [])
            or not topic_id.startswith("C")
        ]
        if invalid:
            raise TutorError("无效案例赛道：" + ", ".join(invalid))
        strategy["case_tracks"] = tracks
        strategy["case_tracks_configured"] = True

    if args.essay_theme:
        themes = list(dict.fromkeys(args.essay_theme))
        if not 1 <= len(themes) <= 3:
            raise TutorError("论文主题请选择 1–3 个")
        invalid = [
            topic_id
            for topic_id in themes
            if topic_id not in topics or "essay" not in topics[topic_id].get("subjects", [])
            or not topic_id.startswith("P")
        ]
        if invalid:
            raise TutorError("无效论文主题：" + ", ".join(invalid))
        strategy["essay_themes"] = themes
        strategy["essay_themes_configured"] = True

    skips = strategy.setdefault("strategic_skips", {})
    if not isinstance(skips, dict):
        raise TutorError("state.json strategic_skips 无效")
    for specification in args.skip_topic or []:
        topic_id, separator, reason = specification.partition("=")
        if not separator or not reason.strip():
            raise TutorError("skip-topic 必须使用 TOPIC_ID=原因，且考点必须存在")
        topic_id = topic_id.strip()
        if topic_id not in topics:
            raise TutorError(f"未知稳定考点 ID：{topic_id}")
        skips[topic_id] = reason.strip()
    for topic_id in args.unskip_topic or []:
        topic_id = topic_id.strip()
        if topic_id not in topics:
            raise TutorError(f"未知稳定考点 ID：{topic_id}")
        skips.pop(topic_id, None)

    save_state_bundle(Path(args.data_dir), profile, state, backup=True)
    print(
        "已更新个人路线：案例 "
        + ("待诊断" if not strategy.get("case_tracks_configured") else ", ".join(strategy.get("case_tracks", [])))
        + "；论文 "
        + ("待诊断" if not strategy.get("essay_themes_configured") else ", ".join(strategy.get("essay_themes", [])))
        + "；战略放弃 "
        + str(len(strategy.get("strategic_skips", {})))
        + " 个"
    )
    return 0


def recommend_payload(profile, state, curriculum, *, today=None, subject=None, limit=5):
    """Pure recommendation entrypoint shared by the local CLI and cloud adapter."""
    args = argparse.Namespace(subject=subject, limit=limit)
    today = today or datetime.now().astimezone().date()
    exam_date = parse_date(profile["exam_date"]) if profile.get("exam_date") else None
    days_to_exam = (exam_date - today).days if exam_date else None
    crunch_mode = days_to_exam is not None and 0 <= days_to_exam <= 3
    allocations = subject_allocations(state, today)
    target_subject = args.subject or select_target_subject(state, allocations)
    maintenance_subject = (
        None if args.subject else select_maintenance_subject(state, target_subject, today)
    )
    strategy = state.get("strategy", {})
    configured_case_tracks = set(strategy.get("case_tracks", []))
    configured_essay_themes = set(strategy.get("essay_themes", []))
    strategic_skips = set(strategy.get("strategic_skips", {}))
    cold_start_groups = (curriculum.get("strategy") or {}).get(
        "comprehensive_cold_start_groups", []
    ) or []
    cold_start_group_by_topic = {
        topic_id: group_index
        for group_index, topic_ids in enumerate(cold_start_groups, 1)
        for topic_id in topic_ids
    }

    ranked: list[dict[str, Any]] = []
    for topic in curriculum["topics"]:
        if topic["id"] in strategic_skips:
            continue
        progress = state.get("topics", {}).get(topic["id"], {})
        survival_resource = any(
            "SURVIVAL.md" in resource or resource.startswith("cheatsheets/")
            for resource in topic.get("resources", [])
        )
        if crunch_mode and not progress and not survival_resource:
            continue
        subjects = topic.get("subjects", [])
        if args.subject and args.subject not in subjects:
            continue
        if (
            topic["id"].startswith("C")
            and strategy.get("case_tracks_configured")
            and topic["id"] not in configured_case_tracks
        ):
            continue
        if (
            topic["id"].startswith("P")
            and strategy.get("essay_themes_configured")
            and topic["id"] not in configured_essay_themes
        ):
            continue
        chosen_subject = target_subject if target_subject in subjects else max(
            subjects, key=lambda subject: allocations.get(subject, 0)
        )
        skill = {
            "comprehensive": "recognition",
            "case": "application",
            "essay": "production",
        }[chosen_subject]
        if skill not in topic.get("skills", []):
            skill = topic.get("skills", [skill])[0]
        mastery = topic_mastery(state, topic["id"], skill)
        need = max(0.08, 1.0 - mastery) if mastery < 1.0 else 0.4
        skill_progress = progress.get("mastery", {}).get(skill, {})
        review_at = (
            skill_progress.get("next_review_at") if isinstance(skill_progress, dict) else None
        )
        due = False
        if review_at:
            try:
                due = parse_date(review_at) <= today
            except TutorError:
                due = True
        if due:
            need = max(need, 0.4 * 1.7)
        due_factor = 1.7 if due else 1.0
        frequency = max(0.0, float(topic.get("frequency_count", 0)))
        confidence_factor = {
            "high": 1.0,
            "medium": 0.9,
            "low": 0.7,
            "expert_estimate": 0.65,
        }.get(str(topic.get("frequency_confidence", "low")), 0.7)
        value = (
            (1.0 + math.log1p(frequency))
            * confidence_factor
            * float(topic.get("priority_weight", 0.5))
            * (1.0 + 0.2 * float(topic.get("quick_win", 0)))
            * (1.0 + 0.2 * float(topic.get("cross_subject_value", 0)))
        )
        cost = max(0.5, float(topic.get("estimated_minutes", 60)) / 60)
        score = allocations[chosen_subject] * need * due_factor * value / cost
        # Pass-first is a hard subject gate, not merely a soft score. This
        # prevents a 75-point strong subject from outranking a 44-point weak one.
        gate = 1 if chosen_subject == target_subject else 0
        expected_prefix = {"comprehensive": "K", "case": "C", "essay": "P"}[chosen_subject]
        track_gate = 1 if topic["id"].startswith(expected_prefix) else 0
        cold_start_group = 999
        if (
            chosen_subject == "comprehensive"
            and state["subjects"]["comprehensive"].get("lower_bound_score") is None
            and int(state["subjects"]["comprehensive"].get("evidence_count", 0)) < 6
        ):
            cold_start_group = cold_start_group_by_topic.get(topic["id"], 999)
        reasons = []
        if state["subjects"][chosen_subject].get("lower_bound_score") is None:
            reasons.append("该科尚未测量，先诊断")
        elif state["subjects"][chosen_subject]["lower_bound_score"] < 45:
            reasons.append("该科保守下界未过线")
        if due:
            reasons.append("已到复习日")
        if crunch_mode:
            reasons.append("考前 3 天，只做错题、保命卡或答题骨架")
        if frequency >= 6:
            reasons.append(f"历年高频证据 {int(frequency)} 次")
        if float(topic.get("cross_subject_value", 0)) >= 0.8:
            reasons.append("三科复用价值高")
        if not reasons:
            reasons.append("当前投入产出比最高")
        ranked.append(
            {
                "topic_id": topic["id"],
                "name": topic["name"],
                "subject": chosen_subject,
                "skill": skill,
                "priority_score": round(score, 4),
                "mastery": round(mastery, 4),
                "review_due": due,
                "estimated_minutes": topic.get("estimated_minutes"),
                "reason": "；".join(reasons),
                "resources": topic.get("resources", []),
                "_gate": gate,
                "_track_gate": track_gate,
                "_strategy_rank": int(topic.get("strategy_rank", 999)),
                "_frequency": frequency,
                "_cold_start_group": cold_start_group,
            }
        )

    ranked.sort(
        key=lambda item: (
            -item["_gate"],
            -int(item["review_due"]),
            -item["_track_gate"],
            item["_cold_start_group"],
            -item["priority_score"],
            item["_strategy_rank"],
            -item["_frequency"],
            item["topic_id"],
        )
    )
    selected = ranked[: args.limit]
    if (
        maintenance_subject
        and args.limit >= 2
        and not any(item["subject"] == maintenance_subject for item in selected)
    ):
        maintenance_item = next(
            (item for item in ranked if item["subject"] == maintenance_subject), None
        )
        if maintenance_item is not None:
            maintenance_item = dict(maintenance_item)
            maintenance_item["reason"] = "三天最低维护；" + maintenance_item["reason"]
            selected[-1] = maintenance_item

    recommendations = [
        {key: value for key, value in item.items() if not key.startswith("_")}
        for item in selected
    ]
    payload = {
        "today": today.isoformat(),
        "safe_target": state.get("strategy", {}).get("safe_target", 52),
        "target_subject": target_subject,
        "maintenance_subject": maintenance_subject,
        "crunch_mode": crunch_mode,
        "days_to_exam": days_to_exam,
        "subject_allocation": allocations,
        "recommendations": recommendations,
        "profile": {
            "exam_date": profile.get("exam_date"),
            "daily_minutes": profile.get("daily_minutes"),
        },
    }
    return payload


def cmd_recommend(args: argparse.Namespace) -> int:
    curriculum = load_curriculum()
    profile, state = load_profile_and_state(args.data_dir)
    payload = recommend_payload(
        profile, state, curriculum,
        today=parse_date(args.today) if args.today else None,
        subject=args.subject, limit=args.limit,
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0

    target_subject = payload["target_subject"]
    allocations = payload["subject_allocation"]
    recommendations = payload["recommendations"]
    print(f"当前优先科目：{target_subject}")
    print(
        "时间分配："
        + "，".join(
            f"{subject} {allocation:.0%}" for subject, allocation in allocations.items()
        )
    )
    for index, item in enumerate(recommendations, 1):
        print(
            f"{index}. [{item['subject']}] {item['topic_id']} {item['name']} "
            f"— {item['reason']}"
        )
    return 0


def privacy_check(data_dir: Path) -> tuple[bool, str]:
    resolved = data_dir.expanduser().resolve()
    try:
        relative_data_dir = resolved.relative_to(REPO_ROOT)
    except ValueError:
        return True, "私人目录位于仓库外，不会被此仓库提交"
    safe_name = relative_data_dir.parts[0] if relative_data_dir.parts else ""
    if not safe_name or safe_name in (".git",):
        return False, "拒绝把私人状态写在仓库根目录或 .git 下"
    candidate = relative_data_dir.as_posix()
    ignored = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", candidate],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if safe_name == ".study" or safe_name.startswith(".study-"):
        if ignored.returncode == 0:
            return True, f"{candidate} 匹配私人目录规则且已被 Git 忽略"
        return False, f"{candidate} 匹配私人目录规则但未被 Git 忽略"
    if ignored.returncode == 0:
        return True, f"{candidate} 已被 Git 忽略"
    return False, f"{candidate} 不匹配私人目录规则且未被 Git 忽略"


def doctor_checks(data_dir: Path) -> tuple[bool, list[dict[str, Any]]]:
    checks: list[dict[str, Any]] = []
    healthy = True

    try:
        curriculum = load_curriculum()
        missing = []
        for topic in curriculum.get("topics", []):
            for resource in topic.get("resources", []):
                local_path = str(resource).split("#", 1)[0]
                if not local_path or not (REPO_ROOT / local_path).exists():
                    missing.append(local_path)
        if missing:
            healthy = False
            checks.append(
                {
                    "name": "curriculum",
                    "healthy": False,
                    "message": "缺少资源：" + ", ".join(sorted(set(missing))),
                }
            )
        else:
            checks.append(
                {"name": "curriculum", "healthy": True, "message": "课程表与资源有效"}
            )
    except TutorError as error:
        healthy = False
        checks.append({"name": "curriculum", "healthy": False, "message": str(error)})

    paths = state_paths(data_dir)
    state_path = paths["state"]
    backup_path = state_path.with_name("state.json.bak")
    if not state_path.exists():
        healthy = False
        checks.append(
            {
                "name": "state",
                "healthy": False,
                "message": "尚未建档；没有学习进度可读取",
            }
        )
    else:
        partial = []
        for key, path in paths.items():
            if not path.exists():
                partial.append(f"缺少 {path.name}")
        if not backup_path.exists():
            partial.append("缺少 state.json.bak")
        try:
            load_json(state_path, "学习状态")
            load_profile_and_state(data_dir)
            validate_state(load_json(state_path, "学习状态"))
            if partial:
                healthy = False
                checks.append(
                    {
                        "name": "state",
                        "healthy": False,
                        "message": "建档不完整，可运行 repair：" + "；".join(partial),
                    }
                )
            else:
                checks.append(
                    {"name": "state", "healthy": True, "message": "state.json 有效"}
                )
        except TutorError as error:
            healthy = False
            checks.append({"name": "state", "healthy": False, "message": str(error)})

    event = None
    if paths["attempts"].exists():
        try:
            attempts = load_attempts(paths["attempts"])
            state = load_json(state_path, "学习状态") if state_path.exists() else None
            validated = validate_state(state) if isinstance(state, dict) else None
            if validated is not None:
                logged_ids = {item["attempt_id"] for item in attempts}
                applied_ids = set(validated.get("applied_attempt_ids", []))
                if not applied_ids.issubset(logged_ids):
                    healthy = False
                    checks.append(
                        {
                            "name": "attempts",
                            "healthy": False,
                            "message": "状态与事件日志集合不一致，请运行 repair",
                        }
                    )
                elif logged_ids - applied_ids:
                    checks.append(
                        {
                            "name": "attempts",
                            "healthy": True,
                            "message": f"{len(logged_ids - applied_ids)} 条待重放事件，下次命令会自动应用",
                        }
                    )
                else:
                    checks.append(
                        {
                            "name": "attempts",
                            "healthy": True,
                            "message": f"{len(attempts)} 条作答事件与状态一致",
                        }
                    )
        except TutorError as error:
            healthy = False
            checks.append({"name": "attempts", "healthy": False, "message": str(error)})

    quarantine_files = sorted(data_dir.glob("attempts.quarantine-*.jsonl"))
    pending_lines = 0
    for path in quarantine_files:
        pending_lines += sum(
            1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
        )
    if pending_lines:
        healthy = False
        checks.append(
            {
                "name": "quarantine",
                "healthy": False,
                "message": (
                    f"{len(quarantine_files)} 个隔离文件共 {pending_lines} 行未计入进度："
                    + ", ".join(path.name for path in quarantine_files)
                    + "（按协议 record 重录后把 .jsonl 改名为 .jsonl.raw 归档）"
                ),
            }
        )

    private, privacy_message = privacy_check(data_dir)
    if private:
        checks.append({"name": "privacy", "healthy": True, "message": privacy_message})
    else:
        healthy = False
        checks.append({"name": "privacy", "healthy": False, "message": privacy_message})
    return healthy, checks


def cmd_doctor(args: argparse.Namespace) -> int:
    healthy, checks = doctor_checks(Path(args.data_dir))
    if args.json:
        payload = {"healthy": healthy, "checks": checks}
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if healthy else 1
    for check in checks:
        marker = "PASS" if check["healthy"] else "FAIL"
        print(f"[{marker}] {check['name']}: {check['message']}")
    return 0 if healthy else 1


def cmd_repair(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    paths = state_paths(data_dir)
    state_path = paths["state"]
    backup_path = state_path.with_name("state.json.bak")
    profile = load_json(paths["profile"], "私人档案")
    if not isinstance(profile, dict):
        raise TutorError("profile.json 顶层必须是对象")
    if profile.get("schema_version") != SCHEMA_VERSION:
        raise TutorError("profile.json schema_version 不受支持")
    attempts = load_attempts(paths["attempts"])
    logged_ids = {event["attempt_id"] for event in attempts}

    current = None
    try:
        current = load_json(state_path, "学习状态")
        validate_state(current)
        if set(current.get("applied_attempt_ids", [])) - logged_ids:
            current = None
    except TutorError as error:
        print(f"检测到学习状态损坏：{error}")

    if current is not None and set(current.get("applied_attempt_ids", [])) == logged_ids:
        if not backup_path.exists():
            atomic_write_json(backup_path, current)
        save_state_bundle(data_dir, profile, current, backup=True)
        print("状态、事件日志与备份有效，无需修复。")
        return 0

    curriculum = load_curriculum()
    source_state = current
    if source_state is None:
        try:
            source_state = load_json(backup_path, "状态备份")
            validate_state(source_state)
            if set(source_state.get("applied_attempt_ids", [])) - logged_ids:
                source_state = None
        except TutorError:
            source_state = None
    strategy_source = (source_state or {}).get("strategy") or {}
    rebuild_started = datetime.now().astimezone()
    rebuilt = new_state(curriculum, profile.get("created_at") or now_iso())
    for key in (
        "pass_line",
        "safe_target",
        "case_tracks",
        "essay_themes",
        "case_tracks_configured",
        "essay_themes_configured",
        "strategic_skips",
    ):
        if key in strategy_source:
            rebuilt["strategy"][key] = strategy_source[key]

    corrupt_path = None
    for event in sorted(attempts, key=lambda item: str(item.get("at", ""))):
        try:
            apply_event_to_state(rebuilt, event, curriculum)
        except TutorError as error:
            stamp = rebuild_started.strftime("%Y%m%dT%H%M%S.%f%z")
            corrupt_path = state_path.with_name(f"{state_path.name}.corrupt.{stamp}")
            corrupt_path.write_bytes(state_path.read_bytes() if state_path.exists() else b"")
            raise TutorError(f"事件日志无法确定性重建，已保留原文件：{error}") from error

    if state_path.exists():
        stamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S.%f%z")
        preserved = state_path.with_name(f"{state_path.name}.corrupt.{stamp}")
        preserved.write_bytes(state_path.read_bytes())
        print(f"原状态已保留为 {preserved.name}")
    save_state_bundle(data_dir, profile, rebuilt, backup=True)
    if current is None:
        print("state.json 缺失或损坏，已依据事件日志重建。")
    else:
        print("已依据事件日志重建；原状态保留为 .corrupt 副本。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="系统架构设计师过线的本地进度引擎"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=REPO_ROOT / ".study",
        help="私人状态目录（默认：仓库根目录 .study）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="建立或恢复私人学习档案")
    init_parser.add_argument("--exam-date", type=str, default=None)
    init_parser.add_argument("--daily-minutes", type=int, default=45)
    init_parser.add_argument("--background", type=str, default="")
    init_parser.set_defaults(func=cmd_init)

    profile_parser = subparsers.add_parser(
        "profile", help="更新已有私人档案的考期、每日预算或背景"
    )
    profile_parser.add_argument(
        "--exam-date", type=str, default=None, help="新的考期（YYYY-MM-DD）"
    )
    profile_parser.add_argument(
        "--clear-exam-date", action="store_true", help="清空考期（考期未定时使用）"
    )
    profile_parser.add_argument(
        "--daily-minutes", type=int, default=None, help="新的每日学习预算（1–1440 分钟）"
    )
    profile_parser.add_argument(
        "--background", type=str, default=None, help="更新匿名技术背景描述"
    )
    profile_parser.set_defaults(func=cmd_profile)

    status_parser = subparsers.add_parser("status", help="查看三科独立进度")
    status_parser.add_argument("--json", action="store_true")
    status_parser.set_defaults(func=cmd_status)

    recommend_parser = subparsers.add_parser("recommend", help="推荐下一项高收益任务")
    recommend_parser.add_argument("--subject", choices=list(SUBJECTS), default=None)
    recommend_parser.add_argument("--limit", type=int, default=5)
    recommend_parser.add_argument("--today", type=str, default=None)
    recommend_parser.add_argument("--json", action="store_true")
    recommend_parser.set_defaults(func=cmd_recommend)

    configure_parser = subparsers.add_parser(
        "configure", help="保存诊断后的案例赛道与论文主题"
    )
    configure_parser.add_argument("--case-track", action="append", default=None)
    configure_parser.add_argument("--essay-theme", action="append", default=None)
    configure_parser.add_argument("--skip-topic", action="append", default=None)
    configure_parser.add_argument("--unskip-topic", action="append", default=None)
    configure_parser.set_defaults(func=cmd_configure)

    record_parser = subparsers.add_parser("record", help="记录一次有效作答")
    record_parser.add_argument("--topic", type=str, required=True)
    record_parser.add_argument("--skill", choices=list(SKILLS), required=True)
    record_parser.add_argument("--score", type=float, required=True)
    record_parser.add_argument("--max-score", type=float, default=1)
    record_parser.add_argument("--attempt-id", type=str, required=True)
    record_parser.add_argument("--item-id", type=str, default=None)
    record_parser.add_argument("--facet", type=str, default=None)
    record_parser.add_argument("--at", type=str, default=None)
    record_parser.add_argument("--wrong-reason", action="append", default=None)
    record_parser.add_argument("--source", type=str, default="")
    record_parser.add_argument(
        "--source-type",
        choices=[
            "official_outline",
            "real",
            "recalled_real",
            "self_authored",
            "simulation",
        ],
        default="self_authored",
    )
    record_parser.add_argument("--duration-seconds", type=int, default=None)
    record_parser.add_argument("--word-count", type=int, default=None)
    record_parser.add_argument("--complete", action="store_true")
    record_parser.add_argument(
        "--confidence", choices=["guess", "unsure", "sure"], default="sure"
    )
    record_parser.add_argument(
        "--mode",
        choices=["diagnostic", "practice", "review", "mock", "full_timed"],
        default="practice",
    )
    record_parser.add_argument("--subject", choices=list(SUBJECTS), default=None)
    record_parser.set_defaults(func=cmd_record)

    mock_parser = subparsers.add_parser("mock", help="记录一科完整限时成绩")
    mock_parser.add_argument("--mock-id", type=str, required=True)
    mock_parser.add_argument("--paper-id", type=str, required=True)
    mock_parser.add_argument("--subject", choices=list(SUBJECTS), required=True)
    mock_parser.add_argument("--score", type=float, required=True)
    mock_parser.add_argument("--max-score", type=float, default=75)
    mock_parser.add_argument("--duration-minutes", type=float, required=True)
    mock_parser.add_argument("--at", type=str, default=None)
    mock_parser.add_argument("--source", type=str, default="")
    mock_parser.add_argument(
        "--source-type",
        choices=["real", "recalled_real", "self_authored", "simulation"],
        default="simulation",
    )
    mock_parser.add_argument("--complete", action="store_true")
    mock_parser.set_defaults(func=cmd_mock)

    doctor_parser = subparsers.add_parser("doctor", help="检查课程、状态和隐私设置")
    doctor_parser.add_argument("--json", action="store_true")
    doctor_parser.set_defaults(func=cmd_doctor)

    repair_parser = subparsers.add_parser("repair", help="从最近有效备份恢复损坏状态")
    repair_parser.set_defaults(func=cmd_repair)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.data_dir = Path(args.data_dir).expanduser().resolve()
    try:
        if getattr(args, "limit", 1) is not None and getattr(args, "limit", 1) <= 0:
            print("错误：limit 必须大于 0", file=sys.stderr)
            return 2
        private, privacy_message = privacy_check(args.data_dir)
        if not private:
            print(
                "拒绝读取或写入可能被 Git 跟踪的私人目录：" + privacy_message,
                file=sys.stderr,
            )
            return 2
        if args.command not in {"init", "profile"}:
            args.data_dir.mkdir(parents=True, exist_ok=True)
        if args.data_dir.exists() and args.command != "init":
            with data_lock(args.data_dir):
                return int(args.func(args))
        return int(args.func(args))
    except TutorError as error:
        print("错误：" + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())