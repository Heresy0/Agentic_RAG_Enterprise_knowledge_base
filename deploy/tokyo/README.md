# 东京生产发布

`release/tokyo` 的每次更新先跑 CI，成功后推送候选镜像。`production-tokyo` 审批页对应同一次运行的提交和镜像摘要。批准后，作业检查该提交仍是发布分支的最新提交，再把候选作业输出的 `sha256` 摘要和提交 SHA 交给东京部署程序。

## 启用部署接入

生产主机的接入配置单独安装。GitHub 作业在接入配置缺失时退出，SSH 连接也要求预先核验的主机密钥。

1. 在东京将 `apply_release.py` 以 `root:root`、`0755` 安装到 `/usr/local/sbin/sopilot-tokyo-deploy`。创建 root 所有且仅 root 可写的 `/etc/sopilot-tokyo-deploy.json`。

   ```json
   {
     "project_dir": "/absolute/path/to/current/preview",
     "project_name": "existing-compose-project"
   }
   ```

   填写正在运行的 Compose 项目目录和项目名。目录中使用现有的 `compose.yaml` 和 `compose.env`。生产主机需要可拉取 GHCR 候选镜像。私有包使用只读拉取凭据。

2. 为专用非 root SSH 账号安装部署密钥，通过 `authorized_keys` 将其限制为固定命令。使用 `visudo` 配置仅允许无参数运行这个程序的规则。示例账号为 `sopilot-deploy`。

   ```text
   restrict,command="sudo -n /usr/local/sbin/sopilot-tokyo-deploy" ssh-ed25519 <deployment-public-key>
   ```

   ```sudoers
   sopilot-deploy ALL=(root) NOPASSWD: /usr/local/sbin/sopilot-tokyo-deploy ""
   ```

3. 在 GitHub 的 `production-tokyo` 环境配置变量 `TOKYO_DEPLOY_SSH_HOST`、`TOKYO_DEPLOY_SSH_USER`，以及机密 `TOKYO_DEPLOY_SSH_PRIVATE_KEY`、`TOKYO_DEPLOY_SSH_KNOWN_HOSTS`。使用专用密钥和从可信渠道核验的主机密钥记录。现有管理员密钥继续用于独立运维。

## 部署范围

部署程序仅通过现有 Compose 项目更新 `knowledge`、`erp`、`mes`，沿用网关和依赖。检查三个容器的实际镜像和就绪接口后，才将新摘要写入 `compose.env` 的 `UNIFIED_IMAGE`。切换失败时按原摘要恢复三个应用服务。该程序不执行数据库迁移、向量索引或数据卷操作。

若主机断电等中断导致运行镜像和 `compose.env` 不一致，下一次部署会停止并报告差异，由运维核对实际运行状态后再继续。
