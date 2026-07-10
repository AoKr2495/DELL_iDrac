# 在 QNAP Container Station 部署 Dell iDRAC Firmware Tool

## 1. 方案说明

原程序使用 Tkinter 桌面界面，Container Station 没有桌面显示环境，因此本目录提供了一个浏览器 Web UI：

- 保留原 Redfish 固件更新与 TSR 收集逻辑；
- 浏览器访问 `http://NAS_IP:8088`；
- 固件文件只读挂载到 `/firmware`；
- TSR 保存到 NAS 的 `data/tsr`；
- 日志保存到 `data/logs/app.log`；
- Web UI 使用 HTTP Basic Auth。

## 2. NAS 上的目录

在 File Station 中建立：

```text
/share/Container/idrac-tool/
├── firmware_core.py
├── web_app.py
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── docker-compose.qnap-no-build.yml
├── config/
│   └── paths.json
├── firmware/
│   ├── R250/
│   ├── R450/
│   ├── R640/
│   ├── R260/
│   └── R660xs/
└── data/
    ├── tsr/
    └── logs/
```

把本部署包全部上传到该目录，并根据 `config/paths.json` 把对应固件 EXE 放进各型号目录。

## 3. 最容易的 Container Station 部署方式

1. 安装并打开 Container Station 3。
2. 进入 **应用（Applications） > 创建（Create）**。
3. 应用名称填写 `idrac-firmware-web`。
4. 打开 `docker-compose.qnap-no-build.yml`，修改：
   - 所有 `/share/Container/idrac-tool` 为实际 NAS 目录；
   - `IDRAC_OLD_PASSWORD`、`IDRAC_NEW_PASSWORD`；
   - `APP_USER`、`APP_PASSWORD`。
5. 把 YAML 粘贴到应用编辑器，先验证，再创建。
6. 首次启动需要从 PyPI 安装 Python 包，因此 NAS 必须能访问互联网。
7. 浏览器打开 `http://NAS_IP:8088`，输入设置的 Web 用户名和密码。

## 4. 推荐的镜像构建方式

若 NAS 可以通过 SSH 使用 Docker Compose：

```bash
cd /share/Container/idrac-tool
cp .env.example .env
# 编辑 .env，设置真实密码
mkdir -p data/tsr data/logs
docker compose up -d --build
```

这种方式会把依赖预装进镜像，容器重启时不需要重新下载依赖。

## 5. 网络检查

容器只需要主动访问 iDRAC，不需要 iDRAC 回连容器。默认 bridge/NAT 网络通常即可，不需要 privileged 模式或 host 网络。

先确认 NAS 本身可以访问：

```bash
curl -k https://192.168.5.8/redfish/v1/
```

再确认容器可以访问：

```bash
docker exec -it idrac-firmware-web python -c \
"import requests; print(requests.get('https://192.168.5.8/redfish/v1/', verify=False, timeout=10).status_code)"
```

若失败，检查：

- NAS 是否有到 `192.168.5.0/24` 的路由；
- QNAP QuFirewall 是否允许容器/NAS 到 iDRAC TCP 443；
- Container Station 的 Docker 网段是否与现有 LAN 网段冲突；
- NAS 是否连接到了能够访问 iDRAC 管理网络的物理网口/VLAN。

## 6. 文件权限

`firmware` 只需要读取权限；`data/tsr` 和 `data/logs` 需要写入权限。如果出现 Permission denied，可在 NAS SSH 中执行：

```bash
chmod -R a+rX /share/Container/idrac-tool/firmware
chmod -R a+rwX /share/Container/idrac-tool/data
```

生产环境可改成更严格的 UID/GID 权限，而不是长期使用 `a+rwX`。

## 7. 重要安全事项

- 不要把 Web 端口直接映射到公网；只允许内网或 VPN 访问。
- 必须修改默认 Web 密码和 iDRAC 密码环境变量。
- `config/paths.json` 不应包含 Windows 路径。
- 固件更新会重启服务器；先停止业务并确认维护窗口。
- 容器重启后 Web 页面中的内存状态会清空，但已提交到 iDRAC 的 Job 不会因此自动取消。

## 8. 常用命令

```bash
# 查看日志
docker logs -f idrac-firmware-web

# 查看持久化日志
tail -f /share/Container/idrac-tool/data/logs/app.log

# 重启
docker restart idrac-firmware-web

# 停止并删除容器（不会删除挂载的数据）
docker compose down
```
