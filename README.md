# Cloud Ops Toolkit

一套可自托管的云资源与主机运维工具。使用 Python 和 SQLite 管理算力目录、作业审批与执行回执，并提供监控采集、权限检查、备份恢复和固定出口模板。仓库里的部署样例使用虚构主机和保留地址。

## 快速体验

在仓库根目录运行网页演示：

```sh
python3.12 -B status-site/project-api/web.py
```

打开终端显示的回环地址。总览页可以预检、确认和回收模拟 Colab 作业，AI 订阅页可以管理示例套餐、额度窗口、重置卡和续费记录。加 `--read-only` 可体验只读权限。演示进程退出后清除临时数据。

安装 uv 后也可以运行命令行演示和回归：

```sh
uv run --locked --script ops.py demo
uv run --locked --script ops.py check
```

`demo` 在临时 SQLite 库上运行真实队列和工程授权逻辑。它模拟 Colab 的预检、确认、执行、交接和回收，验证重复确认返回同一个作业、只读请求被拒、另一个工程查不到该作业。全程只读访问本地源码并写入临时目录，模拟回执不会触发云 API 或 SSH。首次运行 uv 可能需要下载锁定依赖。

## 工具与入口

| 能力 | 入口 | 使用条件 |
| --- | --- | --- |
| 算力目录、工程 API、队列 | [project-api](status-site/project-api)、[jobs.py](status-site/owner/jobs.py) | 本地演示无需账号。部署工程 API 时，SSH 固定命令负责绑定工程身份和写权限。 |
| OCI、GCP、Colab | [厂商执行器](status-site/owner/standalone)、[机型目录](status-site/owner/launch_catalog.py) | 使用自己的项目、区域和独立凭据。OCI 示例预设使用 Phoenix 公共区域，GCP 和 Colab 的能力由实际权限及预检结果决定。 |
| 主机监控、费用与订阅 | [Linux 采集](status-site/owner/host_sample.py)、[OCI 额度](status-site/owner/oci_allowance.py)、[本地用量采集](status-site/owner/cc_switch_usage) | Linux 主机可直接采样。云额度、域名和本地用量需要对应来源的配置。 |
| 手机授权、告警 | [设备策略](status-site/owner/device_access.py)、[Web Push](status-site/webpush) | 新设备默认只读。身份和告警服务需由部署者绑定到自己的内部服务。 |
| 备份与恢复 | [历史备份工具](status-site/backup/backup.py) | 使用自己的加密证书、签名和恢复密钥，定期在独立目录验证恢复。 |
| 固定出口 | [SSH/TUN 双主机模板](vps-ops/phoenix-egress)、[合成配置](examples/egress.json) | Linux、systemd、SSH 和 nftables。渲染后在测试环境确认地址、接口、现有路由和回退。 |

## 自托管与维护

按[网页部署流程](docs/web.md)安装到 Linux，或按[运维流程](docs/operations.md)使用独立 CLI。站点配置包括真实域名、管理员配对和持久数据目录。网页首版提供资产、作业和订阅页面。真实算力申请继续通过现有工程 API 和厂商执行器提交。

`ops.py list` 显示可独立运行的测试组，例如 `uv run --locked --script ops.py check project-api`。涉及 POSIX 权限的测试需要 Linux。
