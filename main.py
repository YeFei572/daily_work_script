from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
import tomllib

import boto3
from botocore.config import Config as BotoConfig


LOGGER = logging.getLogger("db_backup")


@dataclass(slots=True)
class MongoBackupTarget:
    # 单个 MongoDB 备份目标
    name: str
    uri: str
    database: str | None = None


@dataclass(slots=True)
class S3Config:
    # S3 协议对象存储配置（兼容 AWS S3 / MinIO / Ceph）
    endpoint_url: str
    region: str | None
    bucket: str
    prefix: str
    access_key_id: str
    secret_access_key: str


@dataclass(slots=True)
class AppConfig:
    # 应用总配置：备份目录、数据库目标、S3 可选上传、保留策略、重试超时
    backup_dir: Path
    targets: list[MongoBackupTarget]
    s3: S3Config | None
    retain_count: int
    retain_days: int
    mongodump_timeout_seconds: int
    mongodump_retries: int
    mongodump_retry_interval_seconds: int
    s3_timeout_seconds: int
    s3_retries: int
    s3_retry_interval_seconds: int


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MongoDB 定时备份脚本")
    parser.add_argument(
        "--config",
        default="backup_config.toml",
        help="配置文件路径，默认 backup_config.toml",
    )
    return parser.parse_args()


def load_config(config_path: Path) -> AppConfig:
    # 读取并校验配置，尽量在启动阶段发现问题
    if not config_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")

    with config_path.open("rb") as f:
        raw = tomllib.load(f)

    backup_dir_raw = raw.get("backup", {}).get("target_dir")
    if not backup_dir_raw:
        raise ValueError("配置缺失: backup.target_dir")

    retention_raw = raw.get("retention", {})
    retain_count = int(retention_raw.get("retain_count", 7))
    retain_days = int(retention_raw.get("retain_days", 30))
    if retain_count <= 0:
        raise ValueError("retention.retain_count 必须大于 0")
    if retain_days <= 0:
        raise ValueError("retention.retain_days 必须大于 0")

    runtime_raw = raw.get("runtime", {})
    mongodump_timeout_seconds = int(runtime_raw.get("mongodump_timeout_seconds", 1800))
    mongodump_retries = int(runtime_raw.get("mongodump_retries", 3))
    mongodump_retry_interval_seconds = int(
        runtime_raw.get("mongodump_retry_interval_seconds", 5)
    )
    s3_timeout_seconds = int(runtime_raw.get("s3_timeout_seconds", 120))
    s3_retries = int(runtime_raw.get("s3_retries", 3))
    s3_retry_interval_seconds = int(runtime_raw.get("s3_retry_interval_seconds", 5))

    if mongodump_timeout_seconds <= 0:
        raise ValueError("runtime.mongodump_timeout_seconds 必须大于 0")
    if mongodump_retries <= 0:
        raise ValueError("runtime.mongodump_retries 必须大于 0")
    if mongodump_retry_interval_seconds < 0:
        raise ValueError("runtime.mongodump_retry_interval_seconds 不能小于 0")
    if s3_timeout_seconds <= 0:
        raise ValueError("runtime.s3_timeout_seconds 必须大于 0")
    if s3_retries <= 0:
        raise ValueError("runtime.s3_retries 必须大于 0")
    if s3_retry_interval_seconds < 0:
        raise ValueError("runtime.s3_retry_interval_seconds 不能小于 0")

    raw_targets = raw.get("mongodb", {}).get("targets", [])
    if not raw_targets:
        raise ValueError("配置缺失: mongodb.targets（至少需要一个备份目标）")

    targets: list[MongoBackupTarget] = []
    for idx, item in enumerate(raw_targets, start=1):
        name = item.get("name")
        uri = item.get("uri")
        database = item.get("database")
        if not name:
            raise ValueError(f"mongodb.targets[{idx}] 缺失 name")
        if not uri:
            raise ValueError(f"mongodb.targets[{idx}] 缺失 uri")
        targets.append(MongoBackupTarget(name=name, uri=uri, database=database))

    s3_raw = raw.get("s3", {})
    s3_bucket = s3_raw.get("bucket")
    s3_prefix = s3_raw.get("prefix")
    s3_config: S3Config | None = None
    if s3_bucket and s3_prefix:
        normalized_prefix = s3_prefix.strip("/")
        if not normalized_prefix:
            raise ValueError("s3.prefix 不能仅包含斜杠")

        required = ["endpoint_url", "access_key_id", "secret_access_key"]
        missing = [key for key in required if not s3_raw.get(key)]
        if missing:
            raise ValueError(f"s3 启用时缺失必要配置: {', '.join(missing)}")

        s3_config = S3Config(
            endpoint_url=s3_raw["endpoint_url"],
            region=s3_raw.get("region"),
            bucket=s3_bucket,
            prefix=normalized_prefix,
            access_key_id=s3_raw["access_key_id"],
            secret_access_key=s3_raw["secret_access_key"],
        )

    return AppConfig(
        backup_dir=Path(backup_dir_raw),
        targets=targets,
        s3=s3_config,
        retain_count=retain_count,
        retain_days=retain_days,
        mongodump_timeout_seconds=mongodump_timeout_seconds,
        mongodump_retries=mongodump_retries,
        mongodump_retry_interval_seconds=mongodump_retry_interval_seconds,
        s3_timeout_seconds=s3_timeout_seconds,
        s3_retries=s3_retries,
        s3_retry_interval_seconds=s3_retry_interval_seconds,
    )


def run_mongodump(
    config: AppConfig, target: MongoBackupTarget, output_dir: Path
) -> None:
    # 调用 mongodump 导出数据库，支持超时和重试
    cmd = ["mongodump", "--uri", target.uri, "--out", str(output_dir)]
    if target.database:
        cmd.extend(["--db", target.database])

    LOGGER.info("开始备份 MongoDB：%s", target.name)
    for attempt in range(1, config.mongodump_retries + 1):
        LOGGER.info(
            "执行 mongodump（第 %s/%s 次）：%s",
            attempt,
            config.mongodump_retries,
            target.name,
        )
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=config.mongodump_timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            LOGGER.error(
                "mongodump 超时（%s 秒）：%s",
                config.mongodump_timeout_seconds,
                target.name,
            )
            if attempt < config.mongodump_retries:
                time.sleep(config.mongodump_retry_interval_seconds)
                continue
            raise RuntimeError(f"mongodump 超时且重试失败: {target.name}")

        if result.returncode == 0:
            LOGGER.info("MongoDB 备份完成：%s", target.name)
            return

        LOGGER.error("MongoDB 备份失败（第 %s 次）：%s", attempt, target.name)
        if result.stderr:
            LOGGER.error("mongodump 错误输出：%s", result.stderr.strip())
        if attempt < config.mongodump_retries:
            time.sleep(config.mongodump_retry_interval_seconds)
            continue
        raise RuntimeError(f"mongodump 失败: {target.name}")


def preflight_check() -> None:
    # 启动前检查：必须存在 mongodump 可执行命令
    if shutil.which("mongodump") is None:
        raise RuntimeError("未检测到 mongodump 命令，请先安装 MongoDB Database Tools")
    LOGGER.info("环境检查通过：已找到 mongodump 命令")


def zip_and_cleanup(folder_path: Path) -> Path:
    # 备份目录打包为 zip，随后删除原目录
    zip_base = folder_path.parent / folder_path.name
    zip_file = Path(
        shutil.make_archive(str(zip_base), "zip", root_dir=str(folder_path))
    )
    shutil.rmtree(folder_path)
    LOGGER.info("备份目录已压缩并删除原目录：%s", folder_path)
    return zip_file


def upload_to_s3_if_configured(config: AppConfig, zip_file: Path) -> None:
    # 仅在配置了完整 S3 信息时上传，否则直接跳过
    if config.s3 is None:
        LOGGER.info(
            "未配置可用的 S3 上传信息（需同时配置 bucket 与 prefix），跳过上传：%s",
            zip_file.name,
        )
        return

    s3 = boto3.client(
        "s3",
        endpoint_url=config.s3.endpoint_url,
        region_name=config.s3.region,
        aws_access_key_id=config.s3.access_key_id,
        aws_secret_access_key=config.s3.secret_access_key,
        config=BotoConfig(
            # 关闭 botocore 内部重试，统一使用外层重试逻辑
            connect_timeout=config.s3_timeout_seconds,
            read_timeout=config.s3_timeout_seconds,
            retries={"max_attempts": 1},
        ),
    )

    object_key = f"{config.s3.prefix}/{zip_file.name}"

    for attempt in range(1, config.s3_retries + 1):
        LOGGER.info(
            "开始上传到对象存储（第 %s/%s 次）：bucket=%s, key=%s",
            attempt,
            config.s3_retries,
            config.s3.bucket,
            object_key,
        )
        try:
            s3.upload_file(str(zip_file), config.s3.bucket, object_key)
            LOGGER.info("上传完成：%s", object_key)
            return
        except Exception as exc:
            LOGGER.error("上传失败（第 %s 次）：%s", attempt, exc)
            if attempt < config.s3_retries:
                time.sleep(config.s3_retry_interval_seconds)
                continue
            raise RuntimeError(f"S3 上传失败: {object_key}") from exc


def cleanup_old_archives(config: AppConfig, target_name: str) -> None:
    # 历史备份清理：先按天数，再按数量
    now = datetime.now()
    cutoff = now - timedelta(days=config.retain_days)
    pattern = f"{target_name}_*.zip"
    archives = sorted(config.backup_dir.glob(pattern), key=lambda p: p.stat().st_mtime)

    if not archives:
        LOGGER.info("未找到可清理的历史备份：%s", target_name)
        return

    deleted_count = 0

    for archive in archives:
        modified_time = datetime.fromtimestamp(archive.stat().st_mtime)
        if modified_time < cutoff:
            archive.unlink(missing_ok=True)
            deleted_count += 1
            LOGGER.info("按保留天数删除旧备份：%s", archive)

    remaining = sorted(config.backup_dir.glob(pattern), key=lambda p: p.stat().st_mtime)
    if len(remaining) > config.retain_count:
        extra = len(remaining) - config.retain_count
        for archive in remaining[:extra]:
            archive.unlink(missing_ok=True)
            deleted_count += 1
            LOGGER.info("按保留数量删除旧备份：%s", archive)

    LOGGER.info(
        "历史备份清理完成：目标=%s, 保留天数=%s, 保留数量=%s, 删除数量=%s",
        target_name,
        config.retain_days,
        config.retain_count,
        deleted_count,
    )


def backup_one_target(config: AppConfig, target: MongoBackupTarget) -> None:
    # 单个目标执行链路：备份 -> 压缩 ->（可选）上传 -> 清理
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work_folder = config.backup_dir / f"{target.name}_{timestamp}"
    work_folder.mkdir(parents=True, exist_ok=True)
    LOGGER.info("创建备份目录：%s", work_folder)

    run_mongodump(config, target, work_folder)
    zip_file = zip_and_cleanup(work_folder)
    upload_to_s3_if_configured(config, zip_file)
    cleanup_old_archives(config, target.name)


def main() -> None:
    # 主入口：加载配置后依次执行每个目标备份
    setup_logging()
    args = parse_args()
    config_path = Path(args.config)

    try:
        LOGGER.info("读取配置文件：%s", config_path)
        config = load_config(config_path)
        preflight_check()
        config.backup_dir.mkdir(parents=True, exist_ok=True)
        LOGGER.info("备份根目录就绪：%s", config.backup_dir)

        for target in config.targets:
            backup_one_target(config, target)

        LOGGER.info("所有数据库备份任务执行完成")
    except Exception as exc:
        LOGGER.exception("备份任务执行失败：%s", exc)
        raise


if __name__ == "__main__":
    main()
