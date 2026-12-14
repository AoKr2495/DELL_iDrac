# QNAP 8086 工作台 1.0.1 手动切换与回退

本文用于独立离线包中已有 8086 服务的迁移。这是部署包版本。应用继续使用原始 `idrac-tools-workbench:1.0.0` 镜像及原 ID，未修改业务代码或重打标签。实际以现场 Docker 服务端架构、Compose 功能和挂载证据为准。

**先让旧版运行。** 只想暂时关闭时，完成第 1、2、5 节并确认旧版可重新启动，停在第 5 节。要更换版本时依次完成各节。任何命令失败、结果不符或连接中断都先确认实际状态。进入维护窗口后按第 7 节恢复。以下命令由授权人员在 NAS 本地终端或 SSH 中逐段手动执行，不能整页粘贴。

本次只操作 Tools 的 8086。保留旧项目、容器、镜像、目录和数据。不使用原 overlay、`down`、重建、改名、删除或清理命令。不重启 NAS、Docker 或 Container Station。其他端口和服务不在本次切换中。Mac 仅开发测试，现场不从 GitHub 获取应用或依赖。

## 1　当前操作者只读预检

使用实际执行切换的账号和同一个终端。先确认 Docker 指向本台 NAS，任何远程上下文、权限不足或版本不符都要先停下。不要临时放宽 Docker 套接字权限或改用未经批准的管理员账号。

```sh
set +x
umask 077
id
docker context show
docker version --format 'server={{.Server.Os}}/{{.Server.Arch}} version={{.Server.Version}}'
docker compose version
docker compose ls --all
docker compose up --help
docker ps -a --no-trunc --format 'table {{.ID}}\t{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}'
```

- 核对 Container Station 版本和 Docker 服务端 `linux/amd64`。使用 [QNAP 的 Compose V2 命令形式](https://www.qnap.com/en-uk/how-to/faq/article/why-cant-i-use-docker-compose-commands-in-container-station) `docker compose`。确认支持 `--env-file`、`config --quiet` 和下文所有启动参数。不能删掉不支持的保护参数继续。
- 版本命令只证明客户端可用。`compose ls`、`ps` 和下文的定向查询必须由同一操作者成功读取该引擎。只读预检不能证明写权限，另按现场授权确认可导入镜像、制动旧容器、创建和停止新容器、恢复旧策略。不要靠停机试权限。
- 找到**宿主机发布端口**为 8086 的唯一旧容器，保存其完整 ID。记录 其他服务容器、状态和原健康基线。多个候选、宿主网络、代理转发关系不清或旧服务本已异常时先查明。以下变量均替换为现场值，旧容器始终按完整 ID 操作。

```sh
OLD='替换为旧8086容器完整64位ID'
docker inspect --type container --format 'id={{.Id}} name={{.Name}} image={{.Config.Image}} image_id={{.Image}} state={{.State.Status}} auto_remove={{.HostConfig.AutoRemove}} network={{.HostConfig.NetworkMode}}' "$OLD"
docker inspect --type container --format 'project={{index .Config.Labels "com.docker.compose.project"}} service={{index .Config.Labels "com.docker.compose.service"}} files={{index .Config.Labels "com.docker.compose.project.config_files"}}' "$OLD"
docker inspect --type container --format '{{range .Mounts}}{{println .Type .Source "->" .Destination "rw=" .RW}}{{end}}' "$OLD"
docker inspect --type container --format 'restart={{.HostConfig.RestartPolicy.Name}} retries={{.HostConfig.RestartPolicy.MaximumRetryCount}}' "$OLD"
docker port "$OLD"
```

在受控维护记录中**手工保存**完整容器 ID、镜像 ID、项目和清单位置、端口、挂载、原运行状态、重启策略和重试次数。写下可还原值 `no`、`always`、`unless-stopped`、`on-failure` 或 `on-failure:N`，其中 N 为原非零次数。保存外部守护原设置和恢复方法。不能只保存在 SSH 变量中。旧容器须为运行中、非自动删除，镜像仍在本机，未由集群强制重建。`auto_remove=true` 时禁止停机。

不要打印完整 `docker inspect`、`docker compose config`、环境、启动参数、日志或站点文件。不要使用 shell 跟踪、录屏或把口令放进命令。

## 2　核对旧版能否回退

| 旧部署 | 切换前必须核实 |
| --- | --- |
| 标准 build | 按实际镜像 ID 和挂载核实应用在镜像内，保留完整旧容器、镜像、启动文件及配置。回退不依赖重新构建。 |
| qnap-no-build / 免构建 | 若整个旧目录挂到 `/app`、以 Python 基础镜像启动或启动时执行 `pip install`，保留旧代码、依赖清单和原路径。`docker start` 也会重跑启动命令。用相同启动方式和合成数据在隔离环境验证无网重启。无法证明能恢复时不要停旧版，不能临时放开互联网。 |

两类旧部署均使用本包的单份完整清单。禁止同时传入旧清单、挂载整个 `/app` 或带入旧 `command`、`entrypoint`。如旧版存在自定义启动逻辑、非标准路径、命名卷或未知依赖，先逐项适配并演练。旧容器可写层内的历史文件不会自动出现在新容器中。

- 按 [SITE.md](SITE.md) 将实际主机路径逐项对照到容器。`/app/config` 与 `/app/firmware` 只读，`/app/logs` 与 `/app/data` 可写。保留原型号与路径映射、日志文件、TSR 根、历史 JSONL 位置、开关和并发限制。TSR 与 state 各自确认是沿用 data 内原路径，还是独立挂载。核对独立挂载不会遮住另一份已有数据。
- 现有程序启动时会在 **TSR 根和日志文件父目录** 分别写入并删除 `.write-test`，还可能创建历史目录并写日志。首启会写盘。检查实际宿主目录在当前账号可遍历、无路径别名或未批准的链接，核对容器运行身份的 ACL、剩余空间和快照。对新旧两套落点逐一检查，已有文件、目录或悬空链接一律停下处理，不能覆盖或代删。以下只查路径，不试写。

```sh
TSR_HOST='替换为实际TSR根的宿主绝对路径'
LOG_HOST='替换为实际日志文件父目录的宿主绝对路径'
for d in "$TSR_HOST" "$LOG_HOST"; do
  if test -d "$d" && test -x "$d" && test ! -e "$d/.write-test" && test ! -L "$d/.write-test"; then
    printf '%s\n' '探测文件位置空闲'
  else
    printf '%s\n' '停止，目录不明或已有探测文件'
  fi
done
```

## 3　审批、验包和导入

**网络和证书须分开验收。** 只绑定获准管理 IPv4 的 TCP 8086，使用现场已有并获准的外部管理网络。核对网络驱动、路由、同网容器、管理网访问控制和防火墙。限制宿主端口不能阻止同网容器直连。由获准人员在受控配置中私下确认旧 APP_AUTH_ENABLED 和原策略，未知或此前未启用时先完成审批和隔离验证。新版 Web 认证强制开启，HTTP 不加密认证信息，经受控 TLS 入口使用，明文访问须有隔离与明确批准。

独立改密接口严格验证 iDRAC HTTPS 证书，现场 CA 只读挂到 `/run/idrac-ca.pem`，须验证信任链、有效期与目标 IP 匹配。失败时停下，不绕过校验。**原有公共 Redfish 路径仍保留 `VERIFY_SSL=False`，包括固件和 TSR 相关流程。** 设置 CA 不能使显式关闭校验的路径自动变成严格验证。设备身份冒用及凭据暴露风险须在上线前单独审批，未获批准不得用于生产。镜像默认身份也须按现场权限要求评估。

先在无生产网络的独立 Linux amd64 Docker 环境，用合成配置和空的测试挂载完成导入、启动、认证、挂载与回退演练。NAS 上将核对过外层 SHA-256 的离线包解压到全新目录。进入含 `image.tar` 的包根目录，保持旧服务运行。

```sh
PKG=$(pwd -P)
TAG=idrac-tools-workbench:1.0.0
PROJECT=qnap-workbench-8086-v101
SERVICE=tools-web-v101
NEW=qnap-tools-8086-v101
sha256sum -c SHA256SUMS
cat IMAGE_ID MANIFEST_ID
docker image ls --no-trunc --filter "reference=$TAG"
docker ps -a --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}} {{.Names}} {{.Status}} {{.Ports}}'
docker ps -a --filter "name=$NEW" --format '{{.ID}} {{.Names}} {{.Status}} {{.Ports}}'
```

校验清单必须全通过并与独立保存的可信发布记录相符。新项目、新容器名或项目资源已有占用就暂停，先核实上次操作。`--no-recreate` 可能复用残留容器。若标签存在，先做下方镜像核对，匹配则跳过导入。**同名异 ID 时不要导入、覆盖或改标签。** 权限错误不能当成镜像不存在。

仅在确认本机没有该标签且已批准导入时执行一次。

```sh
docker image load -i "$PKG/image.tar"
```

已有或刚导入的镜像都要核对。本包要求镜像 ID 与包内配置摘要 `IMAGE_ID` 一致。清单摘要 `MANIFEST_ID` 仅用于离线完整性核对。若引擎显示其他类型的 ID 则暂停复核。要求平台为 `linux/amd64`，工作目录为 `/app`。记录本机实际 ID 供首启核对。

```sh
docker image inspect --format 'id={{.Id}} platform={{.Os}}/{{.Architecture}} cwd={{.Config.WorkingDir}} user={{json .Config.User}}' "$TAG"
EXPECTED=$(docker image inspect --format '{{.Id}}' "$TAG")
test -n "$EXPECTED" && test "$EXPECTED" = "$(cat IMAGE_ID)" && echo '镜像ID匹配'
```

## 4　独立站点与清单预检

按 [SITE.md](SITE.md) 在包和所有挂载之外新建仅操作者可读写的 `0600` 站点文件。使用干净终端，不能有已导出的 `Q_*` 或 `COMPOSE_*` 变量。不要加载旧 `.env`，不要 `source` 站点文件。保持当前目录为包根，明确传入站点文件。不要把凭据保存在包内或共享目录。

```sh
SITE='替换为站点文件的绝对路径'
PROFILE=$(sh check-site.sh "$SITE") && printf '%s\n' "$PROFILE"
```

仅在检查成功且输出下列单个文件名时继续。若站点文件或挂载变动，重新执行所有预检。检查脚本不检查 Docker 访问权限、远端连通性、CA 信任链或容器实际写权限。

| 输出 | 直接用 data 下的原路径 | 独立挂载 |
| --- | --- | --- |
| `compose.yaml` | TSR、state | 无 |
| `compose.tsr.yaml` | state | TSR |
| `compose.state.yaml` | TSR | state |
| `compose.split.yaml` | 无 | TSR、state |

下面只提取非敏感管理地址和网络名。核对管理地址已经配置在本机，网络已存在、隔离范围及接入端符合授权。若不存在，不自动创建、不接入其他业务网络。确认清单校验退出码为 0，并且服务、镜像各只有约定的一项。

```sh
BIND_IP=$(sed -n 's/^Q_BIND_IP=//p' "$SITE")
MGMT_NET=$(sed -n 's/^Q_MANAGEMENT_NETWORK=//p' "$SITE")
docker network inspect --format 'name={{.Name}} driver={{.Driver}} scope={{.Scope}}' "$MGMT_NET"
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --quiet >/dev/null 2>&1
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --services 2>/dev/null
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --images 2>/dev/null
```

预期服务 `tools-web-v101`，镜像 `idrac-tools-workbench:1.0.0`。只使用所选完整文件，生产命令固定新项目 `qnap-workbench-8086-v101`，容器名 `qnap-tools-8086-v101`。若参数无法解析，按现场流程升级或适配 Compose 后重验，保持旧容器运行。

## 5　获批窗口内停旧版

1. 冻结新操作并通知现场操作者退出。核对应用队列、任务历史、设备侧作业和现场记录，确保无排队或执行中的加载、改密、固件上传或安装、BIOS 操作、重启与重启监测、SupportAssist 收集或 TSR 下载。空页面、健康状态或没有新日志均不能证明设备空闲。状态不明先查清。
2. 确认现有一致性快照、可回退的旧文件与应用状态。确认在隔离副本上验证过旧版仍能读取新版启动产生的文件。检查 Container Station 应用自启、NAS 定时任务、看护脚本、监控补拉和自动更新。记录原设置并经授权暂停**只针对旧 8086** 的自动拉起或重建。无法安全隔离时不开窗。
3. 再次比对旧容器完整 ID、镜像 ID、重启策略及重试次数与手工记录。`always` 在手动停止后，Docker 守护进程重启仍可拉起旧容器，造成端口争抢甚至双写。按 [Docker 重启策略](https://docs.docker.com/engine/containers/start-containers-automatically/) 和 [容器策略更新](https://docs.docker.com/reference/cli/docker/container/update/) 临时制动。已为 `no` 则跳过更新。原策略非 `no` 时，仅在获准变更这一只旧容器的策略后执行下行。不可修改原 Compose 文件。

```sh
docker update --restart=no "$OLD"
```

先验证输出中策略为 `no`、容器 ID 正确且仍在运行。若此时取消切换，恢复第 7 节记录的原策略和外部守护，不能遗留临时设置。

```sh
docker inspect --type container --format 'id={{.Id}} state={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}' "$OLD"
```

4. 停止旧容器。Container Station 的等价操作是「容器 → 选中旧 8086 → 停止（Stop）」。不要选暂停（Pause），不要停止整个应用组。CLI 与界面二选一。以下命令等待正常退出，卡住时另开终端核实，不能强杀。

```sh
docker stop -t -1 "$OLD"
```

5. 核实旧容器仍存在、已退出且策略为 `no`。再次确认 8086 没有容器发布、没有宿主监听，其他服务仍与基线一致。检查覆盖所有接口和 IPv6，若没有 `ss` 可用 `netstat -lnt` 或现场等效只读工具。确认外部守护没有重建旧服务。核实停机后一致性快照，保留所有新旧日志和数据。

```sh
docker inspect --type container --format 'id={{.Id}} state={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}' "$OLD"
docker ps --format 'table {{.Names}}\t{{.Ports}}\t{{.Status}}'
ss -lnt
```

**只为停服时到此结束。** 保留维护记录，按第 7 节恢复旧版。需要换新版时才继续。

## 6　手动首启与放行

重新核对文件和镜像 ID，旧容器仍停止、新项目和新容器名均未占用。仅当下列预检成功、镜像 ID 与第 3 节完全相同、站点文件及目标无变动时继续。

```sh
test "$(sh check-site.sh "$SITE")" = "$PROFILE" &&
  test "$(docker image inspect --format '{{.Id}}' "$TAG")" = "$EXPECTED" &&
  docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" config --quiet >/dev/null 2>&1 &&
  echo '首启前复核通过'
```

只执行一次 [Compose 启动](https://docs.docker.com/reference/cli/docker/compose/up/)。已明确禁止构建、拉取和重建已有容器。默认 `restart: "no"`，失败不会自动回退。

```sh
docker compose --env-file "$SITE" -p "$PROJECT" -f "$PKG/$PROFILE" up -d --no-deps --no-build --pull never --no-recreate "$SERVICE" >/dev/null 2>&1 && echo "启动命令已返回成功，仍须验收"
```

即使命令超时、SSH 中断或返回失败，也先查有没有创建容器。不要反复 `up`。重新连接时从维护记录恢复变量，逐一比对项目、服务、完整 ID、镜像、启动时间。确认新容器属于本次操作后记录 `NEW_ID`。若没有创建或未正常启动，转第 7 节。

```sh
docker ps -a --no-trunc --filter "label=com.docker.compose.project=$PROJECT" --format '{{.ID}} {{.Names}} {{.Status}} {{.Ports}}'
docker inspect --type container --format 'id={{.Id}} project={{index .Config.Labels "com.docker.compose.project"}} service={{index .Config.Labels "com.docker.compose.service"}} image={{.Image}} state={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}' "$NEW"
NEW_ID=$(docker inspect --type container --format '{{.Id}}' "$NEW")
docker inspect --type container --format '{{range .Mounts}}{{println .Source "->" .Destination "rw=" .RW}}{{end}}' "$NEW_ID"
docker port "$NEW_ID"
docker inspect --type container --format 'state={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}absent{{end}}' "$NEW_ID"
```

核对唯一发布为批准地址的 `8086/tcp`，无通配地址和额外端口。核对实际挂载、原 ID 对应的镜像、外部网络及重启策略。等待内部健康检查转为 `healthy`，不把 `running` 或 `starting` 视为验收。再从允许访问的管理端检查，按实际的绑定地址访问，不能假设环回可达。

```sh
curl --noproxy '*' --max-time 8 -fsS "http://$BIND_IP:8086/health"
curl --noproxy '*' --max-time 8 -sS -o /dev/null -w '%{http_code}\n' "http://$BIND_IP:8086/"
docker ps --format 'table {{.Names}}\t{{.Ports}}\t{{.Status}}'
```

- `/health` 应返回状态 ok，根路径未认证应为 401。通过获准入口在浏览器验证登录、工作台和静态资源，核对已有历史、日志和 TSR 位置。确认未授权网段不可访问、其他服务无变化；不得在生产设备上点加载、改密、升级或 TSR 来测试首启。
- 健康检查不能证明固件文件齐备、历史可持久化、TLS 正常或设备可操作。由现场人员私下核对配置、告警和维护记录。首启不通过或状态不清时保持冻结，手动回退。
- 验收通过后仍保留旧容器停止、`restart=no` 和旧版外部守护停用，登记变更。新容器也为手动启动。NAS 或引擎重启后重新确认旧版未启动、8086 空闲、容器身份及挂载未变、探测路径空闲，再按保留的新 ID 手动 `docker start "$NEW_ID"` 并重做检查。更改站点文件不会修改已创建容器，配置变更须另行安排。
- 设备操作另行授权。正常顺序为加载核对身份 → 单台改密并验证 → 现场手动 BIOS → Firmware Update → 确认安装与重启结果 → 采集 TSR。不要将无任务的成功提示当作安装证据。

## 7　手动回退和恢复原策略

1. 停止接单，重新确认无应用和设备在途任务。若发生设备动作或结果不确定，按现场 SOP 核实设备与凭据后处置。回退 Web 服务无法撤销已执行的改密、BIOS、固件或重启。不要用旧快照覆盖新产生的报告、日志或历史。
2. 按第 6 节查明新容器是否已创建。若未创建，跳过停新。若已创建但退出，核实策略为 `no` 且无外部拉起。只对确认属于本次且仍运行的新容器执行下行，不按模糊名称批量停止。

```sh
docker stop -t -1 "$NEW_ID"
```

3. 重做第 5 节端口和守护核对。确认新版已停、不会被拉起，8086 已释放，旧容器与镜像 ID、原挂载和目录仍匹配，`.write-test` 空闲，数据兼容。若旧容器已经自行启动，先排查端口竞争和双写，不能重复启动。如果只改变了旧策略但尚未停旧，直接跳至恢复策略。
4. 旧容器确认已停时，保持 `restart=no`，先手动启动保留的原容器。再次验证原健康基线、原登录页、端口、挂载、任务历史与 其他服务。若旧版退出或触发在线安装，保持自动拉起关闭，按提前演练的离线恢复方案处理，不来回切换。

```sh
docker start "$OLD"
docker inspect --type container --format 'id={{.Id}} image={{.Image}} state={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}}' "$OLD"
docker port "$OLD"
```

5. 旧版健康且原 ID 匹配后，按第 1 节**手工记录**填回原策略，包含原有重试上限。原来就是 `no` 且未改动时跳过更新。不得从当前已制动的容器重新推断原值。原记录不全时先由现场负责人核实。

```sh
ORIGINAL_RESTART='替换为手工保存的原策略及适用的重试上限'
docker update --restart="$ORIGINAL_RESTART" "$OLD"
docker inspect --type container --format 'id={{.Id}} restart={{.HostConfig.RestartPolicy.Name}} retries={{.HostConfig.RestartPolicy.MaximumRetryCount}}' "$OLD"
```

6. 逐项确认策略和次数与原记录相符，再按原设置恢复仅属于旧 8086 的外部守护。确认只有原容器提供 8086、没有新容器被拉起、其他服务正常。记录恢复时间及异常。旧版固件路径可能仍会自动改密，重新开放设备操作前须按旧版流程专项确认。
