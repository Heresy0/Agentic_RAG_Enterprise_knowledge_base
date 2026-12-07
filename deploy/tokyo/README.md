# 东京单 API 与 Worker 生产发布

主线 `7c7b400` 的 CI 文件保留原有检查并加入 `workflow_call`。发布分支对同一提交先运行 CI，成功后将 Python API／索引 Worker 和 Go 向量 Worker 的 `linux/amd64` 镜像推送到 GHCR。`production-tokyo` 审批摘要展示两个镜像和提交。SSH 只接收该次运行的两个摘要，发布分支已前移时作业停止。

## 东京主机接入

主机固定命令使用同一版本 |
| `test_apply_release.py` | 替换 `tests/test_tokyo_apply_release.py` 中的旧三 API 测试，`HELPER` 指向仓库 `deploy/tokyo/apply_release.py` |
| `test_request_release.py` | `tests/test_tokyo_request_release.py`，`ROOT` 指向仓库根目录 |

主机固定命令使用 `tokyo-single-api` 的 `unified` 服务和 `tokyo-routed-workers` 的 `index`、`vector-sync` 服务。它沿用现有 Caddy 和文档列表缓存。API Compose JSON 只替换 `services.unified.image`，Worker `compose.env` 只替换 `TOKYO_INDEX_IMAGE`、`TOKYO_VECTOR_IMAGE`。根所有的 `/etc/sopilot-tokyo-deploy.json` 提供下列实际路径。

```json
{
  "api_project_dir": "/absolute/path/to/running/single-api/project",
  "api_compose_file": "/absolute/path/to/running/single-api/project/runtime/compose.json",
  "worker_project_dir": "/absolute/path/to/running/routed-workers/project",
  "worker_compose_file": "/absolute/path/to/running/routed-workers/project/compose.yaml",
  "worker_env_file": "/absolute/path/to/running/routed-workers/project/private/compose.env",
  "worker_mounts_file": "/absolute/path/to/running/routed-workers/project/private/mounts.json",
  "worker_routes_file": "/absolute/path/to/running/routed-workers/project/private/routes.json"
}
```

发布环境仅允许 `release/tokyo`，由 `Heresy0` 审批并禁止管理员绕过。启用 SSH 时使用专用非 root `sopilot-deploy` 账号和固定 `sudo -n /usr/local/sbin/sopilot-tokyo-deploy` 命令。先核对主机配置和现网 Compose 标签，再配置环境变量 `TOKYO_DEPLOY_SSH_HOST`、`TOKYO_DEPLOY_SSH_USER` 与机密 `TOKYO_DEPLOY_SSH_PRIVATE_KEY`、`TOKYO_DEPLOY_SSH_KNOWN_HOSTS`。镜像仓库若需认证，给主机单独配置只读拉取凭据。

## 验证

在仓库根目录运行 `python -m pytest tests/test_tokyo_apply_release.py tests/test_tokyo_request_release.py -q`。测试模拟 Docker、SSH、就绪和指标接口，不访问实际服务。真实部署经过 GitHub 人工审批后执行。新版本健康检查涵盖三个工作区 `/health/ready` 和每条启用路由的新鲜 Go Worker 成功轮询指标。

发布程序在切换前保存 root 专属的原配置副本，可用于主机断电等中断后的人工核验和恢复。重建后的容器 ID 会变化，回退核对的是原配置字节、原镜像 ID 及就绪状态。
