# 8086 工作台源码与离线验收

[使用入口](README.md) · [新 NAS](site/FIRST-NAS.md) · [原服务迁移](site/QNAP.md) · [独立站点文件](site/SITE.md)

## 版本边界

本分支采用已交付工作台的模板、本地静态资源、Flask 接口与 Redfish 实现。公开源码删去了旧工作站目录和私网默认前缀，使用文档保留网段前缀 `192.0.2.` 及容器路径 `/app/data/tsr` 作为开发缺省。实际站点通过私有配置显式指定，不能照搬示例。现有型号映射沿用仓库版本，现场必须单独核对所用映射与固件。

Dockerfile 只复制工作台代码和依赖。开发构建需要独立的依赖来源，不能代替已核验的离线镜像。禁止从本仓库直接部署。现场从批准包内运行 `sh check-site.sh "$SITE"`，按其输出只选择一份完整清单。四份公开样板及检查器位于 [site](site/)。根目录两个旧 Compose 文件名仅为未拆分布局的兼容副本，都不构建、安装或拉取镜像。不要叠加旧版清单。在 `site/` 目录内运行生成器时，输出参数必须指向尚不存在的空白目标位置。

## 回归入口

在隔离开发机使用 Python 3.12、requirements.txt 中的依赖、cryptography，以及本地 Node、Playwright 和 Chrome。使用已审查的 Docker Compose 独立可执行文件进行配置合成测试。所有测试仅使用合成数据，在仓库根目录运行。不要加载任何站点文件或输入真实密码。浏览器测试启动只绑定环回地址的假设备工作台，输出目录需尚不存在。

```sh
python3 -B -m unittest discover -s tests -p 'test_password.py' -v
python3 -B tests/test_password_tls.py .
python3 -B site/test_site.py "$COMPOSE_BINARY"
TEST_PYTHON="$(command -v python3)" node tests/test_browser.cjs ../workbench-evidence
```

- 12 项工作台接口测试检查加载、明确操作、错误与互斥、防重放、输入和输出脱敏，以及固件与 TSR 不会代改密码。
- 15 项回环 TLS 测试逐阶段模拟错误 CA、IP 不匹配、SN 变化、写后验证及重定向。脚本分别锁定本分支和原始发行镜像中的两份程序摘要。变更源码后先评审再更新测试摘要。
- 9 项站点测试用虚构配置和不存在的 Docker socket 解析四种挂载布局，验证路径、空值、文件权限、符号链接、覆盖风险和端口。测试时使用 Compose v5.8.1。
- 浏览器测试覆盖桌面和窄屏、明暗切换、加载、单行操作、断线恢复、失败、历史及日志。可通过 `CHROME_PATH` 指定已安装的浏览器。

本地回归不能证明实际 Container Station 兼容、生产网络可达、站点证书有效、设备操作成功或旧版回退可靠。先完成获批的隔离验收。仓库没有定时任务、自动发布或部署流程。
