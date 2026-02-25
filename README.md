# MongoDB 定时备份脚本

用于在 Ubuntu 服务器上配合 `cron` 执行：
- 按配置备份一个或多个 MongoDB
- 将备份目录压缩为 zip
- 删除压缩前的备份目录
- 可选上传到 S3 协议对象存储（未配置 bucket 则跳过）
- 支持本地备份保留策略（按天数+按数量）
- 支持 `mongodump` 与 S3 上传的重试/超时控制

## 1. 安装依赖

```bash
uv sync
```

## 2. 配置文件

复制示例配置并修改：

```bash
cp backup_config.example.toml backup_config.toml
```

关键配置说明：
- `backup.target_dir`: 本地备份根目录
- `mongodb.targets`: 需要备份的 MongoDB 列表（避免硬编码）
- `retention.retain_days`: 本地备份最大保留天数
- `retention.retain_count`: 本地备份最大保留数量
- `runtime.mongodump_*`: mongodump 超时与重试参数
- `runtime.s3_*`: 上传超时与重试参数
- `s3.bucket` + `s3.prefix`: 两者都配置才会上传；否则自动跳过

## 3. 手动执行

```bash
uv run python main.py --config backup_config.toml
```

脚本会输出中文日志，便于查看执行过程与错误。

## 4. cron 示例

每天凌晨 2 点执行（请按实际路径修改）：

```cron
0 2 * * * /usr/bin/env bash -lc 'cd /path/to/daily_work_script && /usr/local/bin/uv run python main.py --config backup_config.toml >> /var/log/db_backup.log 2>&1'
```

## 5. 环境要求

- Python 3.13+
- `uv`
- `mongodump` 已安装并在 PATH 中可用
