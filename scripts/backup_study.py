#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""备份 / 校验 / 恢复 .study/ 私人学习状态，保证换会话、换设备不丢进度。

为什么需要它：``.study/`` 被 Git 忽略（协议要求，防止私人项目素材外泄），
所以它不会随仓库推送到 GitHub。换设备时只 clone 仓库 = 进度归零。
本脚本把 ``.study/`` 打包成一个自包含的 zip（含 manifest 校验），
放到仓库外的备份目录，由用户同步到网盘/移动硬盘。

子命令：
  backup   打包 .study/ 到备份目录（自动清理过期备份）
  verify   校验一个备份文件是否完整（manifest 与文件哈希）
  restore  从备份恢复到 .study/（先自动备份当前状态，再覆盖）
  list     列出可用备份

示例：
  python scripts/backup_study.py backup  --dest D:/study-backups --keep 14
  python scripts/backup_study.py verify  D:/study-backups/study-20261208-201500.zip
  python scripts/backup_study.py restore D:/study-backups/study-20261208-201500.zip
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = REPO_ROOT / ".study"
MANIFEST = "study-manifest.json"
# 备份时排除的内容：锁文件、临时文件、以及已归档的原始隔离行（体积大且不再参与进度）
EXCLUDE_SUFFIXES = (".lock", ".tmp", ".raw")
EXCLUDE_NAMES = {".tutor.lock"}


def now_stamp() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def iter_study_files(data_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name in EXCLUDE_NAMES or path.suffix in EXCLUDE_SUFFIXES:
            continue
        files.append(path)
    return files


def count_attempts(data_dir: Path) -> int:
    log = data_dir / "attempts.jsonl"
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text(encoding="utf-8").splitlines() if line.strip())


def cmd_backup(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    dest = Path(args.dest).resolve()
    if not (data_dir / "attempts.jsonl").exists():
        print(f"未找到作答日志，拒绝备份空目录：{data_dir}", file=sys.stderr)
        return 1
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"study-{now_stamp()}.zip"
    files = iter_study_files(data_dir)
    manifest = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_dir": str(data_dir),
        "attempt_count": count_attempts(data_dir),
        "files": {},
    }
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            relative = path.relative_to(data_dir).as_posix()
            payload = path.read_bytes()
            manifest["files"][relative] = {
                "bytes": len(payload),
                "sha256": sha256_bytes(payload),
            }
            archive.writestr(relative, payload)
        archive.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"已备份 {len(files)} 个文件、{manifest['attempt_count']} 条作答事件")
    print(f"备份文件：{target}（{target.stat().st_size / 1024:.1f} KB）")
    if args.keep > 0:
        backups = sorted(dest.glob("study-*.zip"))
        for stale in backups[: -args.keep]:
            stale.unlink()
            print(f"清理旧备份：{stale.name}")
    return 0


def verify_archive(path: Path) -> tuple[bool, str]:
    try:
        with zipfile.ZipFile(path) as archive:
            if MANIFEST not in archive.namelist():
                return False, "缺少 study-manifest.json"
            manifest = json.loads(archive.read(MANIFEST).decode("utf-8"))
            for relative, info in manifest.get("files", {}).items():
                if relative not in archive.namelist():
                    return False, f"缺少文件：{relative}"
                payload = archive.read(relative)
                if len(payload) != info["bytes"] or sha256_bytes(payload) != info["sha256"]:
                    return False, f"校验不通过：{relative}"
    except (zipfile.BadZipFile, json.JSONDecodeError, KeyError) as error:
        return False, f"备份损坏：{error}"
    return True, f"{len(manifest.get('files', {}))} 个文件全部校验通过"


def cmd_verify(args: argparse.Namespace) -> int:
    ok, message = verify_archive(Path(args.archive).resolve())
    print(("PASS " if ok else "FAIL ") + message)
    return 0 if ok else 1


def cmd_restore(args: argparse.Namespace) -> int:
    archive_path = Path(args.archive).resolve()
    data_dir = Path(args.data_dir).resolve()
    ok, message = verify_archive(archive_path)
    if not ok:
        print(f"拒绝恢复：{message}", file=sys.stderr)
        return 1

    if data_dir.exists() and any(data_dir.iterdir()) and not args.force:
        safety = data_dir.with_name(data_dir.name + f"-before-restore-{now_stamp()}")
        shutil.copytree(data_dir, safety)
        print(f"已把当前状态另存为：{safety}")
    data_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read(MANIFEST).decode("utf-8"))
        for relative in manifest["files"]:
            target = data_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(relative))
    print(f"已恢复 {len(manifest['files'])} 个文件，{manifest['attempt_count']} 条作答事件")
    print("下一步请运行：python scripts/tutor.py doctor 及 status 复核")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    dest = Path(args.dest).resolve()
    backups = sorted(dest.glob("study-*.zip"))
    if not backups:
        print(f"目录下没有备份：{dest}")
        return 0
    for path in backups:
        try:
            with zipfile.ZipFile(path) as archive:
                manifest = json.loads(archive.read(MANIFEST).decode("utf-8"))
            stamp = manifest.get("created_at", "?")
            count = manifest.get("attempt_count", "?")
        except Exception:  # noqa: BLE001 - 列表视图不因单个坏文件中断
            stamp, count = "损坏", "?"
        print(f"{path.name}\t{stamp}\t{count} 条\t{path.stat().st_size / 1024:.1f} KB")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="备份 / 校验 / 恢复 .study 学习状态")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="状态目录，默认仓库 .study")
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup", help="打包到备份目录")
    backup.add_argument("--dest", required=True, help="备份目录（仓库外）")
    backup.add_argument("--keep", type=int, default=14, help="保留最近 N 份，0 表示不清理")
    backup.set_defaults(func=cmd_backup)

    verify = sub.add_parser("verify", help="校验备份完整性")
    verify.add_argument("archive")
    verify.set_defaults(func=cmd_verify)

    restore = sub.add_parser("restore", help="从备份恢复")
    restore.add_argument("archive")
    restore.add_argument("--force", action="store_true", help="不另存当前状态")
    restore.set_defaults(func=cmd_restore)

    listing = sub.add_parser("list", help="列出可用备份")
    listing.add_argument("--dest", required=True)
    listing.set_defaults(func=cmd_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())