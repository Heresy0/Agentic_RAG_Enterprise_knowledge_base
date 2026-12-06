# Go 向量删除 Worker

这个 Worker 通过 PostgreSQL 的 `vector_sync_jobs` 消费 `delete` 任务，再调用 Milvus 删除接口。Python 索引 Worker 继续负责文档索引、向量写入和定期回收孤儿向量。

## 本地运行

在 Go Worker 目录运行 `go test ./...`。配置好 `VECTOR_SYNC_TEST_DATABASE_URL` 后，`go run . --once` 会认领并预览一条到期任务，退出时回滚认领事务。

本地联调使用名称以 `_test` 结尾的回环 PostgreSQL 库，以及在本机 Milvus 中建好并加载的 `vector_sync_worker_test` 测试集合。PostgreSQL 测试库使用项目的 `vector_sync_jobs` 表结构。用 `VECTOR_SYNC_TEST_MILVUS_URI` 设置带端口的回环地址。测试实例开启认证时，用 `VECTOR_SYNC_TEST_MILVUS_TOKEN` 提供凭据。测试变量优先从进程环境读取，再从仓库根目录的 `.env` 读取。

`go run . --once --delete-test` 会发送实际的删除请求并提交任务状态。确认删除时同时查询 PostgreSQL 的任务状态和 Milvus 的匹配向量。失败会持久化重试或终态，因此命令正常退出只表示本轮事务正常处理。

## 使用统一工作台模板

以下命令适用于使用仓库根目录 `compose.unified.yaml` 的目标部署。现有的 `workers` profile 默认由 Python 消费删除任务。要交给 Go，使用独立的 `vector-sync-go` profile。两个 Worker 仍须连接同一通用知识库队列与集合。

在目标部署的私有目录新建 `vector-sync-go.env`，按下列变量填写 `knowledge.env` 里的对应值。服务名应在依赖网络内可解析。

| Go 变量 | `knowledge.env` 对应变量 |
| --- | --- |
| `VECTOR_SYNC_DATABASE_URL` | `DATABASE_URL`，支持现有的 `postgresql+psycopg://` URL |
| `VECTOR_SYNC_MILVUS_URI` | `MILVUS_URI` |
| `VECTOR_SYNC_MILVUS_COLLECTION` | `MILVUS_COLLECTION` |

Compose 将现有 `knowledge-worker.token` 只读挂载，再通过 `VECTOR_SYNC_MILVUS_TOKEN_FILE` 提供给 Go。目标机器上的挂载文件需能被容器内 UID `10001` 读取。下列 `test -r` 只检查容器运行身份是否有读取权限。连接串和令牌使用私有配置文件。

在用于 Compose 插值的私有 `compose.env` 中加入以下设置。独立镜像标签便于只更新 Python 索引 Worker。

```dotenv
VECTOR_SYNC_DELETE_ENABLED=false
UNIFIED_INDEX_WORKER_IMAGE=enterprise-knowledge-index-worker:vector-sync-go
```

先用当前源码构建两个 Worker 镜像并重新创建 Python 索引 Worker，使其读取开关。旧 Python 镜像可能忽略新开关，即使健康检查通过，也不能作为 Go 接管的依据。Go 的启动命令会等待更新后的 Python Worker 健康。

```powershell
$composeArgs = @('--env-file', 'tmp/unified-workspace-portable/compose.env', '-f', 'compose.unified.yaml', '--profile', 'vector-sync-go')
docker compose @composeArgs config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Compose 配置无效' }
docker compose @composeArgs build index_worker vector_sync_worker
if ($LASTEXITCODE -ne 0) { throw 'Worker 镜像构建失败' }
docker compose @composeArgs run --rm --no-deps --entrypoint /bin/sh vector_sync_worker -ec 'test -r /run/secrets/milvus_worker_token'
if ($LASTEXITCODE -ne 0) { throw 'Go Worker 无法读取 Milvus 令牌挂载' }
docker compose @composeArgs up -d --no-deps --pull never index_worker
if ($LASTEXITCODE -ne 0) { throw 'Python 索引 Worker 更新失败' }
docker compose @composeArgs up -d --pull never vector_sync_worker
docker compose @composeArgs ps vector_sync_worker index_worker
```

Go 容器出错退出时最多重启三次。排查启动问题时用 `docker compose @composeArgs logs vector_sync_worker`，并检查私有变量和只读令牌挂载。

## Prometheus 监控

`--run` 模式在 `VECTOR_SYNC_METRICS_ADDR` 有值时提供 `GET /metrics`。本地可设为 `127.0.0.1:9091`，统一 Compose 在依赖网络上使用 `vector-sync-worker:9091`。目标注册方式见[统一工作台监控说明](../../deploy/unified_workspace/README.md#可选-go-向量删除监控)。

| 指标 | 含义 |
| --- | --- |
| `enterprise_vector_sync_worker_job_attempts_total` | 已提交任务结果的删除尝试次数，按成功、等待重试或终止失败分组 |
| `enterprise_vector_sync_worker_job_attempt_duration_seconds` | 从认领任务到提交结果的耗时分布 |
| `enterprise_vector_sync_worker_polls_total` | 有任务、空队列和事务错误的轮询次数 |
| `enterprise_vector_sync_worker_last_successful_poll_timestamp_seconds` | 最近一次成功轮询的 Unix 时间戳，空队列也会更新 |

`up{job="enterprise-vector-sync-worker"}` 反映指标接口的可达性。结合轮询错误和成功轮询时间可以判断 Worker 能否持续处理队列。

## 切回 Python

先停止 Go，再将 `compose.env` 中的 `VECTOR_SYNC_DELETE_ENABLED` 改回 `true`，使用同一 Compose 项目重新创建 Python 索引 Worker。

```powershell
docker compose @composeArgs stop vector_sync_worker
if ($LASTEXITCODE -ne 0) { throw 'Go Worker 停止失败' }
# 更新 compose.env 后执行下一行。
docker compose @composeArgs up -d --pull never index_worker
```
