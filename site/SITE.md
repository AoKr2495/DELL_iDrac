# 站点配置与验收边界

先读 QNAP.md。1.0.1 是针对 QNAP 的独立发行编号，**应用和镜像仍为 1.0.0**。复制空白 site.env.example 到新的私有文件，绝对路径，权限 0600，父目录 0700 且无额外共享权限。文件放在发布目录和所有挂载之外。用获准的本地编辑器填值，关闭录屏、回显和调试。不要导出旧 .env、source 文件、打印展开结果或把私有文件加入交付包。只能使用受控的独立会话，清除 Q_、COMPOSE_ 覆盖，确认 Docker 指向本机。任何有容器管理权的人都可能看到容器环境，须限制权限。

| 站点字段 | 人工核对 |
| --- | --- |
| Q_CONFIG、Q_MAP_NAME | 配置目录物理路径与现用映射文件名，例如经确认的 paths.json。只读映射至 /app/config。核对型号、引用路径及固件，不改写清单。 |
| Q_FIRMWARE | 只读固件根，映射 /app/firmware。逐项比对目录、版本和校验值。 |
| Q_CA_FILE | 受信任的公开 CA 证书链 PEM 文件，只读挂载 /run/idrac-ca.pem。无私钥。检查签发链、有效期和设备实际 IP 的 SAN。独立改密要求可信 TLS，原其他路径的限制见 TLS.md。 |
| Q_LOGS、Q_DATA | 既有可写日志目录和数据根，分别映射 /app/logs、/app/data。核对可用空间、配额、容器实际身份权限及原轮转。 |
| Q_TSR、Q_STATE | 实际 TSR 根和任务历史父目录。即使位于数据根下也要填写完整宿主路径。禁止共享给其他写入方。 |
| Q_TSR_TARGET、Q_STATE_TARGET | 原容器内绝对路径。仅支持 /app/data/单层目录 或独立 /app/单层目录，不得遮挡应用。只有核实后才用 /app/data/tsr 与 /app/data/state。拆分挂载若覆盖已有子目录，确认原来也是相同覆盖，挂载点已存在且没有被遮住的待处理数据。 |
| Q_LOG_NAME、Q_HISTORY_NAME、Q_HISTORY_ENABLED | 原日志名、任务 JSONL 文件名及原开关 true 或 false，禁止换名重置历史。 |
| Q_MANAGEMENT_NETWORK、Q_BIND_IP、Q_IP_PREFIX | 已批准且存在的专用 Docker 网络名、NAS 管理地址的明确 IPv4、原三段 IP 前缀含末尾点。管理 ACL 禁止公网和非授权网段。应用内部 HTTP 不加密，须用经批准的隔离管理网络和受控 HTTPS 反代，阻断直连绕过。 |
| Q_APP_USER、Q_APP_PASSWORD、Q_IDRAC_USERNAME、Q_IDRAC_OLD_PASSWORD、Q_IDRAC_NEW_PASSWORD | 使用独立授权的实际配置，单引号包裹。若含换行、单引号或反斜杠，停止复核，不改现场凭据。强制 APP_AUTH_ENABLED=true。 |
| 其余并发、队列及保留字段 | 与现场逐项核对，数字仅为旧模板参考。每台并行和固件暂存上限保持 1。 |

路径要求物理绝对路径，只含英数、下划线、点、斜杠、连字符。禁止符号链接、路径别名、空白、上层共享根和无关业务数据。挂载目标名限英数、下划线与连字符。原布局无法准确映射时暂停，不改原布局。若旧 app 目录曾整体挂载，单独核实其中每个子目录的实际来源及覆盖关系。

在 QNAP 执行 `sh check-site.sh "$SITE"`。脚本只读新私有文件并检查稳定的路径关系和文件类型，拒绝空配置、冲突、危险目录、异常路径以及原应用启动探测会触及的 .write-test。退出非零时停止，不可自行创建、挪走或清除原文件。输出仅选一份独立文件。

| 输出 | 实际拆分 |
| --- | --- |
| compose.yaml | TSR 和 state 均在数据根内 |
| compose.tsr.yaml | 只有 TSR 独立 |
| compose.state.yaml | 只有 state 独立 |
| compose.split.yaml | 两者均独立 |

脚本无法证明业务归属、挂载点隐藏的原数据、NAS ACL、容器写权限、设备身份、固件适配、证书可信或网络隔离。现场先做隔离验收，切换前冻结配置并重做预检。
