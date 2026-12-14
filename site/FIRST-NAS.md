# 8086 工作台 · 新 NAS 首次部署与日常启停

适用于获批的 **Linux amd64 离线发行包 1.0.1**。包内应用镜像沿用 `idrac-tools-workbench:1.0.0`。在 NAS 上操作时，当前目录须是已解压且含 `image.tar`、`SHA256SUMS`、`IMAGE_ID`、`check-site.sh` 和四份完整 Compose 清单的发行目录。GitHub 仅提供源码和说明，现场不从仓库目录部署、不拉取镜像、不联网构建。

| 目的 | 操作 |
| --- | --- |
| 首次安装，尚无 8086 服务或残留资源 | 按第 1 至 4 节逐步执行。 |
| 暂停服务，之后继续沿用原配置 | 按第 5 节停止，再按第 6 节启动同一个容器。 |
| 改 TSR 保存目录 | 先读第 7 节。更改 `site.env` 不会热更新，启停原容器也不会采用新挂载。 |
| 已有另一版 8086，需要替换 | 保持原服务运行，先按对应离线包的迁移手册核对原部署和恢复条件。不要执行本文的首次创建命令。 |

只允许获准人员在受控终端逐段执行。任何一步失败、状态不符或会话中断，先核实实际状态再决定下一步。**禁止用 `down`、`rm`、强制重建、改名或清理命令解决容器名和端口冲突。** 保留原容器、镜像、站点文件、报告和历史，不重启整台 NAS 或 Docker，不影响其他服务。

## 1　核对平台、空闲端口和离线镜像

先在与生产设备隔离的 Docker 环境中，用合成配置和空目录演练启动、登录、停服和恢复。现场核对离线包来自已批准渠道，外层 SHA-256 与单独取得的可信摘要一致。解压到新目录，进入含 `image.tar` 的包根目录。关闭命令跟踪和录屏，使用未导出 `Q_*`、`COMPOSE_*` 覆盖项的干净终端。

```sh
set +x
umask 077
PKG=$(pwd -P)
PROJECT=qnap-workbench-8086-v101
SERVICE=tools-web-v101
NAME=qnap-tools-8086-v101
TAG=idrac-tools-workbench:1.0.0
sha256sum -c SHA256SUMS
docker context show
docker version --format 'server={{.Server.Os}}/{{.Server.Arch}}'
docker compose version
docker compose up --help
docker compose ls --all
docker ps -a --no-trunc --format 'table {{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}'
docker image ls --no-trunc --filter "reference=$TAG"
ss -lnt
```

- 所有文件校验通过。Docker 指向本机，服务端为 `linux/amd64`。核实当前账号具有读取、导入及管理该容器的权限，Compose V2 支持下文全部参数。不要删减保护选项。
- 确认项目名、容器名均未占用，宿主 TCP 8086 无监听或转发冲突。无 `ss` 时可用 `netstat -lnt`。同时检查容器发布、IPv4、IPv6 和外部守护。遇到已停止的同名容器，也要先辨认原部署。
- 如果本机已有同名镜像，直接核对 ID。仅当成功查询、确认标签不存在并已获准导入时，执行一次下行。权限异常不代表镜像不存在。

```sh
docker image load -i "$PKG/image.tar"
```

导入后或沿用本机已有镜像时，执行下列核对。要求平台为 `linux/amd64`、工作目录为 `/app`，配置 ID 与 `IMAGE_ID` 完全相同。`MANIFEST_ID` 不能替代该比对。同名异 ID、身份或权限不明时停止，不覆盖、不更换标签。

```sh
docker image inspect --format 'id={{.Id}} platform={{.Os}}/{{.Architecture}} cwd={{.Config.WorkingDir}} user={{json .Config.User}}' "$TAG"
EXPECTED=$(cat "$PKG/IMAGE_ID")
test -n "$EXPECTED" && test "$(docker image inspect --format '{{.Id}}' "$TAG")" = "$EXPECTED" && echo '镜像 ID 匹配'
```

## 2　独立准备站点文件与持久目录

从 `site.env.example` 新建私有 `site.env`。用受控编辑器填写，放在**发行目录和所有挂载路径之外**。父目录权限 `0700`、文件权限 `0600`，不允许共享、链接或跟踪到版本库。保留全部必填键，每个键只出现一次。不要直接加载旧 `.env`，禁止 `source`、导出整份文件、打印完整环境、完整 `inspect` 或展开的 Compose 配置。具有容器管理权限的人可能看到环境中的凭据。

| 字段 | 放行前必须确认 |
| --- | --- |
| `Q_CONFIG`、`Q_MAP_NAME`、`Q_FIRMWARE` | 已配置与获准设备匹配的型号及路径映射、完整固件和校验记录。配置目录与固件目录分别只读挂至 `/app/config` 和 `/app/firmware`。离线应用镜像不会补齐现场材料。 |
| `Q_CA_FILE` | 已批准的 CA 证书链 PEM，非空、可读、不含私钥。只读挂至 `/run/idrac-ca.pem`。核实有效期、签发链及设备地址与证书 SAN 一致。 |
| `Q_LOGS`、`Q_DATA`、`Q_LOG_NAME` | 日志目录、数据根与日志文件名。前两项分别可写挂至 `/app/logs` 和 `/app/data`。 |
| `Q_TSR`、`Q_STATE` | 两个**宿主机物理绝对目录**，分别保存 TSR 及任务历史。即使在数据根内部也必须填完整路径。 |
| `Q_TSR_TARGET`、`Q_STATE_TARGET` | 两个**容器内绝对目录**。常见布局为 `/app/data/tsr` 和 `/app/data/state`。仅在核实后使用。 |
| `Q_HISTORY_NAME`、`Q_HISTORY_ENABLED` | 经批准的历史 JSONL 文件名及 `true` 或 `false`。首次安装先明确留存要求，后续不得通过换名重置历史。 |
| `Q_MANAGEMENT_NETWORK`、`Q_BIND_IP`、`Q_IP_PREFIX` | 已存在且已批准的专用管理网络、本机明确的管理 IPv4、带末尾点的三段设备地址前缀。拒绝通配绑定、共享默认网络和非授权访问。 |
| Web 和设备身份字段 | 五个身份及口令值使用单引号包裹。含单引号、反斜杠或换行时暂停核对。不要把真实值放到命令或公开文档。 |
| 其他限制 | 逐项确认队列、并发、轮转和历史保留值。正整数填写，`Q_MAX_PER_SERVER_TASK` 和 `Q_MAX_FIRMWARE_STAGING` 均须为 `1`。 |

挂载源须预先存在，禁止路径别名、空白、符号链接或交叉复用无关数据。现场按包内 `SITE.md` 核对路径约束、实际容器身份的 ACL、配额和可用空间。首启和再次启动都可能写入日志、创建历史目录，并在日志和 TSR 根创建及删除 `.write-test`。这些位置有任何同名文件、目录或悬空链接都须停下核对，不代删。

Web 强制认证，应用内部 HTTP 不加密。需有经批准的管理网络、访问控制和受控 HTTPS 入口，限制同网容器直连和绕过代理。独立改密要求可信 TLS。原有部分固件、TSR 等 Redfish 路径仍显式关闭证书验证，挂入 CA 不会自动修复这些路径。按包内 `TLS.md` 评审剩余风险，未获批准不要进行生产设备操作。

## 3　选择且只用一份完整清单

用新站点文件的绝对路径替换占位文字。保持当前工作目录不变。

```sh
SITE='替换为私有site.env的绝对路径'
PROFILE=$(sh "$PKG/check-site.sh" "$SITE") && printf '%s\n' "$PROFILE"
```

脚本须成功且仅返回下表的一个文件名。它只检查配置和本地路径关系，不能证明 Docker 写权限、证书可信、设备可达、固件适配或数据归属。

| 输出 | TSR | 任务历史目录 |
| --- | --- | --- |
| `compose.yaml` | 数据根内 | 数据根内 |
| `compose.tsr.yaml` | 独立挂载 | 数据根内 |
| `compose.state.yaml` | 数据根内 | 独立挂载 |
| `compose.split.yaml` | 独立挂载 | 独立挂载 |

仅提取管理地址及网络名。核实管理地址已分配给本机，实际网络已隔离且存在。检查清单校验成功，服务和镜像各只有一项，分别与 `SERVICE` 和 `TAG` 一致。任何输出与预期不符均停止。

```sh
BIND_IP=$(sed -n 's/^Q_BIND_IP=//p' "$SITE")
MGMT_NET=$(sed -n 's/^Q_MANAGEMENT_NETWORK=//p' "$SITE")
docker network inspect --format 'name={{.Name}} driver={{.Driver}} scope={{.Scope}}' "$MGMT_NET"
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --quiet >/dev/null 2>&1 && echo '清单校验通过'
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --services 2>/dev/null
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --images 2>/dev/null
```

## 4　首次创建与验收

仅限第一次安装，确认站点文件和挂载已经冻结、端口空闲、无同名资源且镜像未变。下列命令不构建、不拉取、不重建已有容器。`--no-recreate` 可能复用残留容器，不能代替预检。

```sh
test -n "$PROFILE" &&
  test "$(sh "$PKG/check-site.sh" "$SITE")" = "$PROFILE" &&
  test "$(docker image inspect --format '{{.Id}}' "$TAG")" = "$EXPECTED" &&
  docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --quiet >/dev/null 2>&1 &&
  docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" up -d --no-deps --no-build --pull never --no-recreate "$SERVICE" >/dev/null 2>&1 &&
  echo '首次创建命令已返回成功，继续验收'
```

无论成功、失败还是连接中断，都先查实际结果，不能重复执行创建。检查只有本次项目的预期容器，核实名称、完整 ID、项目、服务、镜像 ID 和运行状态。

```sh
docker ps -a --no-trunc --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}} {{.Names}} {{.Status}} {{.Ports}}'
docker inspect --type container --format 'id={{.Id}} project={{index .Config.Labels "com.docker.compose.project"}} service={{index .Config.Labels "com.docker.compose.service"}} image={{.Image}} state={{.State.Status}}' "$NAME"
```

将已核实的完整容器 ID 填入下方，记录在私有维护记录中。记录包版本、镜像 ID、清单名、站点文件版本与位置、端口、网络和实际挂载，不记录口令。

```sh
CID='替换为已核实的完整64位容器ID'
docker inspect --type container --format 'id={{.Id}} state={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}} auto_remove={{.HostConfig.AutoRemove}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}absent{{end}}' "$CID"
docker inspect --type container --format '{{range .Mounts}}{{println .Source "->" .Destination "rw=" .RW}}{{end}}' "$CID"
docker inspect --type container --format '{{range $name, $net := .NetworkSettings.Networks}}{{println $name}}{{end}}' "$CID"
docker port "$CID"
```

- [ ] 核对挂载来源与读写模式、唯一获准网络、唯一绑定的 8086/TCP、`restart=no` 及 `auto_remove=false`。独立挂载不得遮住待处理数据。
- [ ] 等待容器健康状态变为 `healthy`。仅有 `running` 或 `starting` 不算通过。在获准的管理路径执行下面两条**不带凭据**的检查。若网络策略只允许代理入口，改用已核实的 HTTPS 入口验证，禁止为测试放开直连。

```sh
curl --noproxy '*' --max-time 8 -fsS "http://$BIND_IP:8086/health"
curl --noproxy '*' --max-time 8 -sS -o /dev/null -w '%{http_code}\n' "http://$BIND_IP:8086/"
```

- [ ] 健康响应应显示 `ok`，未认证根路径应返回 `401`。通过获准 HTTPS 入口验证登录、工作台、静态资源和历史位置。不得以真实改密、固件安装、重启或采集 TSR 作为首启测试。
- [ ] 任一项失败时不开放业务。先确认实际容器及任务状态，必要时按下一节停止并保留现场。

## 5　停服，保留原容器与数据

1. 暂停接单并排空任务，核实应用队列、任务历史、设备作业和维护记录。确认无加载、改密、固件安装、BIOS 操作、重启监测、SupportAssist 收集或 TSR 下载。健康页面不能证明没有在途任务。
2. 从维护记录恢复 `CID`，重新核对第 4 节的身份、镜像、挂载及策略。只允许操作确认属本次部署且正在运行的容器。若为自动删除、策略不是 `no`、有外部自动拉起或任务状态不明，先停止维护流程并核清。
3. 按完整 ID 等待正常退出。也可在容器管理界面仅对同一容器选择“停止”。两种方式选一种，不选择暂停，不强杀。

```sh
docker stop -t -1 "$CID"
docker inspect --type container --format 'id={{.Id}} state={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}' "$CID"
docker ps --format 'table {{.Names}}\t{{.Ports}}\t{{.Status}}'
ss -lnt
```

应能查到同一容器、状态 `exited`、策略 `no`，且 8086 已释放。只需停服时到此结束。停服不会撤销已经执行的设备操作。

## 6　再次启动原容器

此流程适用于配置及挂载均未改变的情况，包括 NAS 或 Docker 重启后的手动恢复。重新进入原离线包根目录，按维护记录恢复变量并核实完整 ID 和原镜像。确认原容器已退出、没有其他写入方、端口空闲、管理网络可用、实际目录和原站点文件完全一致。重新执行第 3 节，核实 `.write-test` 位置仍空闲。相同的清单名并不能证明配置未变。

```sh
docker start "$CID"
```

按第 4 节**仅重做验收**，核对同一 ID、健康、登录和目录。不要重复执行首次创建。`docker start` 沿用原容器的环境和挂载，不读取更新的 `site.env`。

## 7　更换 TSR 保存路径

**先确定改的是宿主目录还是容器内部路径。** 如果只是把报告保存到另一处磁盘目录，优先保留原 `Q_TSR_TARGET`，只在新版私有站点文件中修改 `Q_TSR`。无需改应用源码、型号映射、历史目录或原发行包。路径变动不会搬迁已有报告。

| 期望布局 | 站点文件与挂载要求 |
| --- | --- |
| TSR 位于数据根内 | 例如 `Q_TSR_TARGET` 为 `/app/data/tsr` 时，`Q_TSR` 必须填写 `Q_DATA` 对应物理目录下 `tsr` 子目录的完整绝对路径。不可在文件中写变量引用。 |
| TSR 独立于数据根 | `Q_TSR` 指向已批准、真实存在且与数据根互不包含的专用目录。如果目标仍为 `/app/data/tsr`，数据根下也须预先有真实的 `tsr` 挂载点。独立挂载会遮住原先的子目录，必须先核清旧内容的可见性和使用方。 |
| 需要改变容器内目标 | 只支持 `/app/data/单层目录` 或 `/app/单层目录`，末段限英文字母、数字、下划线和连字符。不得遮挡应用或与状态目录重叠。若希望使用数据根内另一子目录，容器目标末段与宿主子目录名必须一致。 |

1. 保持旧服务不变，在另一处受控私有目录新建一份 `site.env`，保留原文件和原路径。确认新目录的权限、配额、探测位置、原有报告、历史引用和依赖该目录的只读使用方。不得直接用新挂载遮住已有文件。涉及数据迁移或其他服务改挂须独立评审。
2. 在同一离线包根目录，另设变量指向**候选配置**。仅做预检，记录选中的完整清单。即使清单名没有变化，也要逐项核对实际源和目标。

```sh
NEXT_SITE='替换为新版私有site.env的绝对路径'
NEXT_PROFILE=$(sh "$PKG/check-site.sh" "$NEXT_SITE") && printf '%s\n' "$NEXT_PROFILE"
docker compose --env-file "$NEXT_SITE" -p "$PROJECT" -f "$PKG/$NEXT_PROFILE" config --quiet >/dev/null 2>&1 && echo '候选配置校验通过'
```

3. **这类变更需要重建容器，必须单独评审创建与切换方案。** 本发行包固定项目名和容器名，停止原容器仍会占用其名称。只改项目参数、重启、重新执行 `up --no-recreate` 都不能完成受控换挂载。没有核准的独立项目和不冲突的新容器名、隔离演练结果及回退方案时，到预检为止，保持原服务运行。
4. 获准后按独立变更方案排空任务、保留一致性快照、按第 5 节停原容器并确认端口已释放。保留原容器、数据与配置，在核准的新部署中创建替代容器。禁止双实例同时写入。按第 4 节核验新 ID、实际 TSR 挂载、日志、历史及服务健康。需要验证实际报告落点时先在隔离环境使用合成数据。
5. 回退时先冻结业务，核实并停止替代容器，确认无在途操作、端口空闲、旧配置和数据兼容，再按第 6 节启动保留的原容器。保留变更期间产生的新报告、日志和历史，不用旧快照覆盖。
