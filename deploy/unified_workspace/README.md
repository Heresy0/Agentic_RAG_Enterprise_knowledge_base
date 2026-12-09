# 8000统一工作台

默认入口提供三个工作区：`/`通用知识、`/erp/` ERP、`/mes/` MES。三个后端使用同一代码镜像，各自保留数据库、资料和授权；Caddy只发布`127.0.0.1:8000`，API与Worker不发布主机端口。前端API、登录回调、退出地址和PKCE状态遵循工作区前缀。

## 可移植模板

仓库根目录的[`compose.unified.yaml`](../../compose.unified.yaml)是应用层模板，网关挂载同目录的[`Caddyfile`](../../Caddyfile)。模板供**新目标机器**配置使用，不替换本机正在使用的私有Compose。要求Docker Compose 2.30或以上（本轮使用2.31验证），使用[`env_file.format: raw`](https://docs.docker.com/reference/compose-file/services/#format)，密码中的`$`不会被二次插值。模板没有凭据、机器绝对路径、固定容器名或固定子网。

| 文件 | 复制后用途 |
| --- | --- |
| [.env.example](.env.example) | Compose项目名、镜像、私有目录、外部网络和资料卷名称，保存为私有`compose.env` |
| [common.env.example](common.env.example) | 共享模型配置与OIDC，API密钥留空，保存为`common.env` |
| [knowledge.env.example](knowledge.env.example) | 通用库连接、Redis及原Milvus集合，保存为`knowledge.env` |
| [erp.env.example](erp.env.example) | ERP库、Redis、集合及只读适配器令牌，保存为`erp.env` |
| [mes.env.example](mes.env.example) | MES库、Redis、集合及只读适配器令牌，保存为`mes.env` |

服务先读取`common.env`，再读取自己的工作区文件；工作区值覆盖共享值。挂载位置、子路径、导航开关由Compose固定，数据库和凭据不写入YAML。默认启动网关及三个API；`workers` profile额外启用通用库索引与质量Worker，与现有统一部署的范围一致。ERP/MES API保留字段问答、工序/卡、批次/步骤、映射和历史接口；它们的独立后台任务若需执行，应另按对应数据库配置Worker，不能让通用Worker处理三库。

## 可选单 API 入口

在仓库根目录将[单 API 覆盖文件](compose.single-api.yaml)放在 `compose.unified.yaml` 之后。一个 FastAPI 进程直接发布 `127.0.0.1:8000` 并提供 `/`、`/erp/`、`/mes/` 和各自的登录回调。现用工作台继续由原部署配置启动。

沿用下文的外部网络、原件卷、OIDC 客户端和私有配置。`common.env` 提供共享配置，三个工作区文件以只读方式挂载，由 API 按 `KEY=VALUE` 原样读取。值中的 `$`、`#` 和引号按字面值处理，注释单独写一行。每个工作区文件都须填写所属工作区的 `DATABASE_URL` 和 `REDIS_URL`，各自使用既有数据库权限、Milvus 读令牌和原件卷。容器里的原件挂载调整后，存入数据库的受管文件 URI 继续沿用 `/app/data/documents`，后台 Worker 可按既有规则读取。

可在隔离环境用独立项目名和空闲端口验证。若两个项目同时运行，使用独立依赖网络和测试数据。以下命令假定私有 `compose.env` 已指向测试环境并设置 `UNIFIED_API_HOST_PORT=18000`。测试 OIDC 客户端需允许这个端口上的三个回调和退出地址。

```powershell
$singleApiArgs = @('--env-file', 'tmp/unified-workspace-portable/compose.env', '-p', 'knowledge-single-api-test', '-f', 'compose.unified.yaml', '-f', 'deploy/unified_workspace/compose.single-api.yaml')
docker compose @singleApiArgs config --quiet
if ($LASTEXITCODE -ne 0) { throw '单 API Compose 配置无效' }
docker compose @singleApiArgs up -d --build --wait knowledge
```

检查三个前缀下的 `/health/ready`、页面、登录回调、资料和历史权限。若需要多工作区 Worker，将 `compose.worker-routing.yaml` 加在单 API 覆盖文件之后，按下文配置并启动对应 Worker。

单 API 覆盖文件已挂载 ERP 共享原件供 MES 只读访问。在 `mes.env` 设置下文三项共享配置即可启用。单 API 组合可通过 `shared-manufacturing` profile 启动独立 ERP 索引 Worker。采用多工作区 Worker 路由时，共享资料的写入归属由路由文件指定。

Prometheus 可在依赖网络中抓取 `knowledge:8000/metrics`。HTTP、模型及其他进程级指标汇总三个工作区，根路径的数据库派生指标按通用工作区刷新。每个单 API 进程配置一个抓取目标即可。

## 新机器准备

先按[基础部署](../../README.md)、[ERPNext接入](../../docs/ERPNEXT_INTEGRATION.md)、[OpenMES接入](../../docs/OPENMES_INTEGRATION.md)准备依赖。此模板不创建或初始化以下资源，也不在启动时迁移、重建索引或导入评测夹具。

基础Compose只启用依赖服务，不同时启动其`api`、`worker`、`quality-worker`或旧独立工作台；8000入口由本模板网关提供，避免重复入口和重复消费任务。

- PostgreSQL 须具备项目所需的 pg_search 等依赖。恢复三个工作区各自的数据范围，保留租户、用户、知识库、业务授权、映射、会话、快照和账本的原 ID。
- 三个原件卷分别恢复到目标Docker volume，填写其真实名称。卷声明为`external`，避免用自动创建的空卷代替已有资料。
- 一致地恢复Milvus集合、向量及服务账号权限；完整迁移还需对应etcd/MinIO状态。SQL分块和向量需对应，不能用空索引冒充恢复成功。
- 恢复Keycloak realm、用户身份及OIDC配置，保留用户`sub`与平台用户映射；仅重建同名账号不能恢复原权限。保留ERPNext/OpenMES上游数据、只读适配器和源身份。
- 准备一个可访问上述依赖的外部Docker网络，填写`UNIFIED_DEPENDENCY_NETWORK`。将PostgreSQL、各Redis、Milvus、Keycloak和两个适配器接入该网络，使用可解析的容器DNS；容器里的`127.0.0.1`不能指向宿主依赖。网关另连普通边缘网络，API通过依赖网络访问模型供应商；不要把依赖网络配置为阻断外网的内部网络。

以下命令均在**新机器的仓库根目录**执行。新建私有目录并复制空值示例；实际密钥、连接串和源配置只保存在被忽略的`tmp/`：

```powershell
New-Item -ItemType Directory -Path tmp/unified-workspace-portable
Copy-Item deploy/unified_workspace/.env.example tmp/unified-workspace-portable/compose.env
Copy-Item deploy/unified_workspace/common.env.example tmp/unified-workspace-portable/common.env
Copy-Item deploy/unified_workspace/knowledge.env.example tmp/unified-workspace-portable/knowledge.env
Copy-Item deploy/unified_workspace/erp.env.example tmp/unified-workspace-portable/erp.env
Copy-Item deploy/unified_workspace/mes.env.example tmp/unified-workspace-portable/mes.env
```

补齐 `DATABASE_URL`、原集合名、供应商配置、API 密钥和适配器只读令牌。工作区共用 PostgreSQL 数据库时，各自沿用原有 schema、角色和 URL 连接选项。不同工作区可使用各自的模型和 Milvus 地址覆盖共享配置，Redis 地址也按目标环境填写。`UNIFIED_PRIVATE_DIR` 的相对路径从 `compose.unified.yaml` 所在目录解析，示例指向仓库内的 `tmp/unified-workspace-portable/`。也可填写新机器上的绝对路径，Windows 建议使用正斜杠。

服务env文件使用原样值，不给值额外套引号；连接串中的URL特殊字符仍需按URL规则编码。Compose插值文件`compose.env`采用通常的Compose语法。

私有目录还需准备：

| 文件 | 内容 |
| --- | --- |
| `knowledge-api.token`、`erp-api.token`、`mes-api.token` | 对应Milvus只读账号的`username:password`，由Compose secrets只读挂载 |
| `knowledge-worker.token` | 通用库索引Worker的Milvus写账号；启用Worker时使用 |
| `erp-sources.json`、`mes-sources.json` | 恢复的源配置，分别使用`execution_selection`与`batch_step_selection` |
| `erp-evaluation-registry.json`、`mes-evaluation-registry.json` | 恢复的源注册记录，供现有质量审核/评测链路核验 |

源配置和注册结构见[ERP源示例](../../config/erpnext_sources.example.json)、[ERP注册示例](../../config/erpnext_evaluation_registry.example.json)、[MES源示例](../../config/openmes_sources.example.json)、[MES注册示例](../../config/openmes_evaluation_registry.example.json)。示例中的租户ID和全零摘要是占位符，须替换为恢复数据中的真实值；适配器地址、`token_env`、只读令牌及源描述摘要须匹配。地址或源修订变化应走既有核验/审核流程，不回填旧快照。Linux上须让镜像中的非root应用用户能读取挂载的凭据文件，文件型Compose secrets不会自动替你调整宿主文件所有者。

OIDC公开客户端使用PKCE S256，配置精确回调及退出地址：

```text
http://127.0.0.1:8000/
http://127.0.0.1:8000/erp/
http://127.0.0.1:8000/mes/
```

浏览器使用的issuer和容器可达的JWKS地址分别填写。网关不读取模型或数据库凭据；模板不包含Keycloak管理员凭据。

## 检查、构建和启动

只检查配置，不连接依赖或启动容器：

```powershell
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml --profile workers config --quiet
```

实际env文件会进入解析结果，使用`--quiet`避免把凭据打印到终端或报告。配置检查不验证数据库、向量、源身份或文件访问权限，不能代替目标机器验收。

默认通过仓库根`Dockerfile`构建全部API/Worker共用镜像，**不依赖本机旧零模型基础镜像**。也可载入已归档镜像并在`UNIFIED_IMAGE`指定其标签或摘要；严格复现时记录应用和Caddy镜像的摘要，使用已归档镜像时跳过构建。

```powershell
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml pull gateway
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml build knowledge
```

若已从归档载入Caddy镜像，也跳过`pull gateway`；后续使用`--pull never`启动，不隐式更换已准备的镜像。

恢复目标库并完成备份核对后，按目标库的实际版本显式执行所需迁移；命令只应作用于新目标库，不回灌或降级现有库：

```powershell
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml run --rm --no-deps knowledge python -m alembic upgrade head
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml run --rm --no-deps erp python -m alembic upgrade head
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml run --rm --no-deps mes python -m alembic upgrade head
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml up -d --pull never
```

确认三个工作区健康、登录回调、ERP工序/卡、MES批次/步骤和原历史可读后，再按需要启动Worker：

```powershell
docker compose --env-file tmp/unified-workspace-portable/compose.env -f compose.unified.yaml --profile workers up -d --pull never
```

质量Worker使用现有`--allow-model-calls`模式，会处理已排队且有预算授权的任务。迁移时先核对旧队列再启用，不为验证模板新建评测任务。API仍可按用户提问调用模型；模板不自动发问、索引或运行黄金题。

## 可选 Go 向量同步监控

启用 `vector-sync-go` 或下文的多工作区 Worker 路由后，Go Worker 在依赖网络内通过 `vector-sync-worker:9091/metrics` 提供指标。使用现有 Prometheus 时，将 `UNIFIED_DEPENDENCY_NETWORK` 设置为它已经加入、且可访问 PostgreSQL 和 Milvus 的 Docker 网络。本机基础 Compose 的这条网络为 `enterprise_knowladge_default`。`9091` 仅供容器网络访问。

根目录 `compose.yaml` 将 `monitoring/vector-sync-targets` 只读挂载给 Prometheus。作业 `enterprise-vector-sync-worker` 从该目录动态发现 JSON 目标。监控服务加载此配置后，在启用 Go Worker 的部署中复制目标示例。

```powershell
Copy-Item monitoring/vector-sync-targets/vector-sync-worker.json.example monitoring/vector-sync-targets/vector-sync-worker.json
```

用 `up{job="enterprise-vector-sync-worker"}` 核对抓取状态。多个部署共享同一依赖网络时，把 JSON 里的目标改为对应 Go Worker 的唯一容器 DNS 名称。默认只保留 `.json.example`，没有活跃的 Go 抓取目标。停用 Go Worker 时，删除本地目标文件或将其内容设为 `[]`。

## 可选的多工作区 Worker 路由

[Worker 路由附加模板](compose.worker-routing.yaml)通过 `workers` profile 启动两个进程。Python `index_worker` 按路由消费文档索引任务和读取原件，Go `vector_sync_worker` 消费相同写路由的向量写入和删除任务，并定期回收孤儿向量。两个进程读取同一份只读挂载的 `WORKER_ROUTES_FILE`。质量评估使用独立的 `quality-evaluation` profile。

1. 在私有目录复制 [环境示例](worker-routing.env.example) 为 `worker-routing.env`、[路由示例](worker-routes.example.json) 为 `worker-routes.json`。Python 启动检查使用 `worker-routing.env` 的 `DATABASE_URL`，模型配置仍来自 `common.env`。
2. 按已有队列的租户、知识库 UUID、Milvus 地址和集合填写 `routes`。每条写路由必须设置 `database_url_file`。模板将 `knowledge-worker-db.url`、`erp-worker-db.url`、`mes-worker-db.url` 只读挂载到路由 JSON 所在目录，两进程都可以按相对文件名读取。每个文件包含一行带单一主机和数据库名的 PostgreSQL URL。使用已完成迁移的 schema，并通过 `options=-csearch_path%3Dworkspace_erp` 这样的连接选项指定 schema。两进程在每条新连接上都会核对任务表和文档表的归属。
3. 同一个数据库队列中，一个 `(tenant_id, knowledge_base_id)` 只允许一条写路由。同一个物理 Milvus 集合也有相同约束，即使各路使用不同的 PostgreSQL schema。独立队列和独立集合可以分别索引相同范围。原件记录中的旧路径前缀填入 `source_document_storage_dir`，卷在 Python 容器内的路径填入 `document_storage_dir`。
4. 在私有目录准备各工作区的 Milvus 读令牌及 `knowledge-worker.token`、`erp-worker.token`、`mes-worker.token`。Python 索引进程使用写令牌和三个独立的可写原件卷。Go 挂载路由、连接串和写令牌文件。启用质量进程时，它使用同样的原件路径、只读原件卷和各路读令牌。ERP/MES 实时质量评估使用各自的来源配置与注册文件，`worker-routing.env` 中的适配器只读令牌名称按配置中的 `token_env` 填写。确保挂载可由相应容器的非 root 用户读取，Go 容器使用 UID `10001`。

ERP/MES 共用已有集合和租户知识库时，可保留 ERP 的写入归属，在 MES 路由设置 `"index_enabled": false`。质量进程仍可用 MES 的数据库和读令牌处理该路由的 `scopes`，该路由的索引和向量写入暂停。其他 ERP 归属的范围可登记到 MES 的 `quality_scopes`，前提是该范围属于同一 Milvus 地址和集合中的写路由。

如果 MES 为仅质量路由且没有写令牌，从路由中删去 `milvus_worker_token_file`，再通过最后加载的私有覆盖文件省去两个进程的 MES 写令牌挂载。例如：

```yaml
services:
  index_worker:
    secrets: !override
      - knowledge_api_token
      - knowledge_worker_token
      - erp_api_token
      - erp_worker_token
      - mes_api_token
  vector_sync_worker:
    secrets: !override
      - knowledge_worker_token
      - erp_worker_token
```

把路由模板放在基础模板和可选的共享制造模板之后，私有凭据覆盖文件再放在路由模板之后。路由模板关闭 Python 的向量队列和向量孤儿回收，启用 Go 全同步，并从组合中移除独立的 ERP 共享索引服务。构建完成后，先用原 Compose 入口停止当前处理重叠队列的索引、向量和质量 Worker，再启动路由组合。旧容器也需要显式停止。

从仓库根目录配置和启动。Python Worker 使用 `UNIFIED_ROUTED_WORKER_IMAGE` 指定的镜像，Go Worker 使用 `VECTOR_SYNC_GO_IMAGE` 指定的镜像。以下命令假定 API 已启动，且切换前已确认现有队列的归属和依赖健康。

```powershell
$routedWorkerArgs = @('--env-file', 'tmp/unified-workspace-portable/compose.env', '-f', 'compose.unified.yaml', '-f', 'deploy/unified_workspace/compose.worker-routing.yaml', '--profile', 'workers')
docker compose @routedWorkerArgs config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Worker 路由 Compose 配置无效' }
docker compose @routedWorkerArgs build index_worker vector_sync_worker
if ($LASTEXITCODE -ne 0) { throw 'Worker 镜像构建失败' }
# 此处先按原部署入口停止占用相同队列的旧 Worker。
docker compose @routedWorkerArgs up -d --wait --no-deps --pull never index_worker
if ($LASTEXITCODE -ne 0) { throw 'Python 索引 Worker 未就绪' }
docker compose @routedWorkerArgs up -d --no-deps --pull never vector_sync_worker
if ($LASTEXITCODE -ne 0) { throw 'Go 向量同步 Worker 启动失败' }
docker compose @routedWorkerArgs ps index_worker vector_sync_worker
```

需要处理质量任务时，单独执行 `docker compose @routedWorkerArgs --profile quality-evaluation up -d --no-deps --pull never quality_worker`。该进程沿用现有预算授权，处理已排队的质量任务。

回退时先用路由组合停止 Go 和 Python 索引 Worker，同时停止已启用的路由质量 Worker。再用原 Compose 入口和原队列配置重新启动处理对应队列的服务。切回 Python 向量同步时，将原配置里的 `VECTOR_SYNC_ENABLED` 和 `VECTOR_SYNC_DELETE_ENABLED` 均恢复为 `true`。

## 可选文档列表缓存

文档列表缓存默认关闭。启用前，先确认目标工作区的 PostgreSQL
已应用 `4d2f7a9c1b60` 迁移，并准备一个该 API 可以访问的独立 Redis。

只在需要启用的工作区配置。以通用工作区的 `knowledge.env` 为例：

```dotenv
DOCUMENT_LIST_CACHE_REDIS_URL=redis://document-list-cache:6379/0
DOCUMENT_LIST_CACHE_NAMESPACE=dev-knowledge
```

将示例主机名替换为实际 Redis 地址。命名空间按部署和工作区区分。
修改后按部署流程重新创建对应的 API 容器，使它读取新的环境变量。

Prometheus 抓取该 API 的 `/metrics` 后，可以用下面的查询观察
最近 30 分钟的命中、未命中、坏数据和 Redis 读取错误：

```promql
sum by (result) (increase(enterprise_document_list_cache_reads_total[30m]))
```

要关闭缓存，将对应工作区的 `DOCUMENT_LIST_CACHE_REDIS_URL` 置空，
再重新创建对应的 API 容器。

## 可选的制造共享知识库

ERP 负责审核、发布和索引，MES 查询同一批已发布的制造资料。启用后，MES 将 ERP 的共享文档和分块投影为本库只读记录，复用原有的知识库列表、检索、引用预览及步骤映射。原件由 ERP 的文档卷提供，MES 以只读方式挂载。

ERP 发布库上传的资料由服务端直接标记为需要制造复核。编辑者在「预览／复核」里登记制造适用性、复核并发布。单 API 部署从 MES 的订阅配置读取这批共享库 UUID。独立部署 ERP API 时，在其 `erp.env` 中设 `MANUFACTURING_SHARED_LIBRARY_PUBLISHER_KB_IDS`，填写与 MES 订阅一致的逗号分隔 UUID；单 API 也可用它补充 ERP 发布范围。

1. 在隔离的 ERP、MES 数据库中选定共享知识库。两边须已有相同的租户及知识库 UUID，并分别核对文档访问授权及工厂业务授权。已复制的演示库可以沿用相同 ID。同步范围按知识库划定，首批可选择包含 HC-A17 指导书、变更通知及首件检验规范的库。
2. 在私有 `mes.env` 中填写示例文件的三项共享库设置。`MANUFACTURING_SHARED_LIBRARY_SOURCE_DATABASE_URL` 使用 ERP PostgreSQL 的只读账号，授予连接、schema 使用及 `knowledge_bases`、`documents`、`document_chunks`、`document_parents` 四张表的查询权限。`MANUFACTURING_SHARED_LIBRARY_KB_IDS` 填逗号分隔的共享库 UUID。`MANUFACTURING_SHARED_LIBRARY_SOURCE_STORAGE_DIR` 使用附加模板提供的 `/app/shared-manufacturing-documents`。
3. ERP 和 MES 使用同一个 Milvus 集合及同一嵌入配置。只为 ERP 发布方配置该集合的写凭据。索引 Worker 的向量清理以 ERP 数据库为准，因此启用它前要确认集合里的存量向量均由 ERP 管理。若已有 ERP 索引 Worker，沿用该 Worker。

从仓库根目录将 [共享库附加模板](compose.shared-manufacturing.yaml) 加在根 `compose.unified.yaml` 后面。相对路径仍从仓库根目录解析。下面的命令适用于已准备好应用镜像的隔离试点。先检查配置，再启动服务。

```powershell
$sharedComposeArgs = @('--env-file', 'tmp/unified-workspace-portable/compose.env', '-f', 'compose.unified.yaml', '-f', 'deploy/unified_workspace/compose.shared-manufacturing.yaml')
docker compose @sharedComposeArgs config --quiet
docker compose @sharedComposeArgs up -d --pull never
```

如试点还需启动 ERP 索引 Worker，在私有目录准备专用 `erp-worker.token`，然后在同一条命令的 `up` 前加 `--profile shared-manufacturing`。ERP 的 Python Worker 处理 ERP 队列的索引和删除。通用工作区的 Worker 使用自己的数据库和集合，按 [Go 向量删除 Worker](../../services/vector_sync_worker_go/README.md) 的方式切换通用队列消费。

在现有 ERP 页面发布资料后，用两边的问答分别核对引用是否指向同一文档版本、在制工单是否仍按规则选版，以及撤回后是否都停止用于新问答。企业制度确需用于工单时，可将经批准的原文条款作为受控资料上传到 ERP 的共享库，在正文中标记企业文件编号、版本、条款位置及适用范围。原文件换版或撤回时，发布负责人同步复核或撤回摘录。

## 本机现有部署

本机已验收的统一部署使用源码`a995666`构建的同一镜像，后续main合并未重新部署。原三库、资料、权限、历史及旧容器备份保留，8005/8006停止常驻。既有环境仍使用忽略目录`tmp/unified-workspace-8000-20261114-r1/compose.json`，**本次不切换为上述模板**。

同目录的[`Dockerfile`](Dockerfile)保留了当时复用本机依赖镜像的离线构建方式；它是历史部署路径，不是新机器的构建前提。原备份、启动及回退范围见[统一部署验收](../../docs/reports/unified-workspace-8000-20261114-r1.md)。本次模板只做离线配置检查，没有启动新容器、修改原配置、恢复数据或产生新的模型成绩。
