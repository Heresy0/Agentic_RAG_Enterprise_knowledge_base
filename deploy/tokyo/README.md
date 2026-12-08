# 东京单 API 与 Worker 生产发布

发布分支对同一提交先运行 CI，成功后将 Python API／索引 Worker 和 Go 向量 Worker 的 `linux/amd64` 镜像推送到 GHCR。独立只读作业读取两个摘要的清单后，`production-tokyo` 等待人工审批。候选摘要和提交记录在本次运行的构建摘要里。审批后，部署作业将这两个摘要和短期拉取凭据通过受限 SSH 发送到东京。发布分支已前移时，部署作业停止。

## 东京主机接入

主机固定命令使用 `tokyo-single-api` 的 `unified` 服务和 `tokyo-routed-workers` 的 `index`、`vector-sync` 服务。统一 API 只将容器端口 `8000` 发布到东京主机的 `127.0.0.1:18000`，现有 Nginx 从 `8443` 转发到该回环端口。发布期间保持 Nginx、Xray 和文档列表缓存运行。API Compose JSON 只替换 `services.unified.image`，Worker `compose.env` 只替换 `TOKYO_INDEX_IMAGE`、`TOKYO_VECTOR_IMAGE`。根所有的 `/etc/sopilot-tokyo-deploy.json` 提供下列实际路径。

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

发布环境仅允许 `release/tokyo`，由 `Heresy0` 审批并禁止管理员绕过。SSH 使用专用非 root `sopilot-deploy` 账号和固定 `sudo -n /usr/local/sbin/sopilot-tokyo-deploy` 命令。将仓库中的 `deploy/tokyo/apply_release.py` 安装到该路径，核对主机配置和现网 Compose 标签。发布环境配置变量 `TOKYO_DEPLOY_SSH_HOST`、`TOKYO_DEPLOY_SSH_USER` 与机密 `TOKYO_DEPLOY_SSH_PRIVATE_KEY`、`TOKYO_DEPLOY_SSH_KNOWN_HOSTS`。

两个 GHCR 镜像包都需授权本仓库的 Actions 读取。部署作业用具备 `packages: read` 权限的短期令牌。东京固定命令把凭据保存在 `/run` 下仅 root 可读的临时 Docker 配置中，拉取结束后清理。

## 验证

在仓库根目录运行 `python -m pytest tests/test_tokyo_apply_release.py tests/test_tokyo_request_release.py -q`。测试模拟 Docker、SSH、就绪和指标接口。真实部署经过 GitHub 人工审批后执行。发布程序核对 API 仅发布预期回环端口，通过该端口检查三个工作区的 `/health/ready` 和登录配置，并验证每条启用路由的新鲜 Go Worker 成功轮询指标。

发布程序在切换前保存 root 专属的原配置副本，可用于主机断电等中断后的人工核验和恢复。重建后的容器 ID 会变化，回退核对的是原配置字节、原镜像 ID 及就绪状态。
