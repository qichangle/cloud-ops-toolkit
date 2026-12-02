# 运维流程

## 从只读查询开始

复制 [库存样例](../examples/inventory.json) 到 `status-site/owner/inventory.json`。按需填写 `accounts`、`hosts`、`domains` 和 `dashboard`。需要通过 SSH 采集时，把 [SSH 示例](../examples/hosts.ssh.example) 复制到 `vps-ops/hosts.ssh`，替换地址和账号，通过独立可信通道确认主机公钥。运行数据库、证书、令牌和填写后的配置应保存在私有目录或本机。

在 Linux 机器直接采集主机指标：

```sh
python3 -B status-site/owner/host_sample.py
python3 -B status-site/owner/host_sample.py --compute
```

OCI 额度查询使用默认 OCI 配置文件 `~/.oci/config`，可用 `--config-file` 指定。给查询单独创建只读 profile：

```sh
uv run --python 3.12 --with oci==2.193.0 python -B status-site/owner/oci_allowance.py READONLY us-phoenix-1
```

OCI 供应范围通过部署者的 compartment、subnet、镜像和实例登录公钥绑定。OCI 只读快照如需识别单独的供应 compartment，可通过 `CLOUDOPS_OCI_COMPARTMENT_SHA256` 提供该 compartment ID 的 SHA-256。OCI 统计和配额根据账号、区域和查询权限得出，公开价格快照仅供参考。

GCP 只读 OAuth 使用 `gcp-mcp/authorize.py`。将自己的桌面 OAuth 客户端 JSON 保存至 `CLOUDOPS_GCP_AUTH_DIR` 下的 `oauth-client.json`，按需要提供 `CLOUDOPS_GCLOUD_SDK_LIB`。常驻执行器单独绑定 GCP project 和最低权限的执行身份。Colab 只读采集可通过 `CLOUDOPS_COLAB_ADC_FILE` 和 `CLOUDOPS_COLAB_ACCOUNT_SHA256` 指定本地授权和预期账号。实际启动及回收使用独立的 Colab CLI 授权。

## 审批和执行

1. 查询规格目录和数据更新时间。对拟用规格运行只读预检，核对区域、容量、费用、权限和磁盘。
2. 确认申请并记录原始作业 UUID。重复请求沿用该 UUID 和参数。
3. 由部署在私网或本机的执行器领取。确认实际资源 ID、标签、所属工程，以及交接方式。面板和工程 API 可读取回执。
4. 先停止任务、核对产物，再提交可用的回收预检。实例与启动盘删除分别确认。核对厂商回读、磁盘状态和费用后关闭作业。

[工程 API 服务](../status-site/project-api/server.py) 接受一行 JSON，协议字段为 `version`、`operation` 和 `arguments`。SSH 固定命令示例为 `python3 -B server.py --db /var/lib/cloudops-device/jobs.db serve --project example-project`。该命令使用已有执行器数据库的工程归属表，部署时先在同一个数据库上运行 `init`。普通调用保持默认只读。按需通过 `--allow-preview`、`--allow-apply`、`--allow-release-preview`、`--allow-release` 授权。私网服务使用可信登录通道和专用身份。只有沙箱演示可以用模拟执行回执。

HTTP 设备服务监听回环地址。与反向代理集成时，由代理在私有路径验证身份，且要由操作系统限制谁可直连内部端口。用 `CLOUDOPS_PANEL_ORIGIN` 配置实际 HTTPS 地址，并按部署需要使用 [本机访问规则模板](../status-site/owner/loopback-guard.nft)。设备策略以空授权作为默认值，实际写权限在后端校验。

## 备份与固定出口

备份工具用 `capture` 读取白名单快照和队列历史，生成加密、签名的归档。用 `recover` 在离线环境核对校验值、签名与归档内容，`--out` 必须是新目录。另行安排订阅数据、凭据和密钥保管。运行 `python3 -B status-site/backup/backup.py capture --help` 和对应的 `recover --help` 查看参数。

固定出口先在隔离目录渲染，再由管理员分两端实施：

```sh
python3 -B vps-ops/phoenix-egress/render.py examples/egress.json rendered-egress
```

先根据真实子网、主机名、地址和网卡填写自己的 JSON，检查隧道地址、监听端口、DNS 与管理通路。网关导入客户端新生成的公钥，客户端独立核验网关主机公钥。按安装器的 `key`、`stage`、`enable`、`verify` 顺序进行，确认替代管理通道和断线行为后再提交切换。默认的自动回退窗口为五分钟。样例原点带 OCI 元数据验证，其他厂商需要按自己的环境替换这项验证。
