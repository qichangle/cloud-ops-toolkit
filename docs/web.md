# 自托管网页

## 先运行模拟环境

`python3.12 -B status-site/project-api/web.py` 在 `127.0.0.1:28744` 启动临时演示。用浏览器打开终端显示的地址，完成「预检 → 确认模拟申请 → 模拟回收」，再进入 AI 订阅编辑示例记录。演示使用本地临时数据和模拟回执。另开一个实例时可用 `--port` 修改端口。加 `--read-only` 可验证同一页面的只读行为。

## 安装到 Linux

1. 创建专用系统账号 `cloudops-device`，将发行版文件放到 root 管理的 `/opt/cloudops/releases/<版本>`，再让 `/opt/cloudops/current` 指向该版本。安装 [systemd 模板](../examples/cloudops-web.service) 到系统服务目录，核对 Python 安装路径。配置 `/etc/cloudops/web.env`，设置 `CLOUDOPS_PANEL_ORIGIN=https://你的站点地址`。
2. 将 [Caddy 模板](../examples/Caddyfile) 加入站点配置。在 Caddy 服务环境设置 `CLOUDOPS_SITE_HOST` 和 `CLOUDOPS_VIEWER_HASH`，用 `caddy hash-password` 生成密码哈希。用 `caddy validate` 检查后再加载配置。
3. 在共享宿主机上，按 [回环端口规则](../status-site/owner/loopback-guard.nft) 限制 28744 端口到 Caddy、root 和后端专用身份。后端把来自回环且带 Caddy 注入头的请求视为已验证只读访问。这项限制须在启动服务之前生效。
4. 启动 `cloudops-web.service` 后，用 Caddy 的查看者凭据登录，确认首页和订阅列表可查看、写请求返回 403。
5. 如需编辑，在服务账号下、带同样的 `CLOUDOPS_PANEL_ORIGIN` 环境运行 `python3.12 -B status-site/project-api/web.py --state-dir /var/lib/cloudops-device --issue`。把短时票据输入首页的登记表单，浏览器会收到设备会话 Cookie。用同一浏览器确认订阅编辑入口出现。

持久模式会把状态保存在 `--state-dir`。可追加 `--snapshot /path/to/snapshot.json` 显示已有资产采集快照。订阅数据沿用原有数据库结构；接入用量观测需要另行配置原有采集模块。演示实例只绑定回环端口，不应放到反向代理后公开。

## 升级和回退

先用候选版本运行本地演示与回归，并备份持久状态和站点配置。停止网页服务后切换 `current` 指向新版本，重新启动并检查只读访问、已登记设备和订阅编辑。回退时停止服务并恢复先前的版本链接。如果数据结构有变，按照该版本迁移说明处理；恢复备份前保留当前数据，以免覆盖上线之后的编辑。新旧版本使用相同的反向代理配置时无需重新加载 Caddy。
