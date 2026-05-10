# CF-DDNS

生产级 Cloudflare 聚合 DDNS 守护进程。

多台机器可通过 DNS 记录的 `comment` 字段各自管理自己的 A 记录，共享同一域名。

## 特性

- 通过 Cloudflare `comment.exact` 过滤，多机器共享域名互不干扰
- 支持 **IPv4 (A) / IPv6 (AAAA) / 双栈**，`auto` 模式下自动适配单栈或双栈机器
- 支持同时维护多个域名
- Zone ID 自动从域名查询，只需提供 API Token 和域名
- 多 IP 检查源自动切换（v4 / v6 独立检测）
- 支持显式指定多个 IP，同时维护多条 A / AAAA 记录
- HTTP 重试 + 指数退避 + API 限流处理
- systemd 集成（Restart=always）
- 零第三方依赖（纯 Python 3 标准库）

## 一键安装

```bash
curl -fsSL https://raw.githubusercontent.com/studyforever1164/cf-ddns/main/install.sh | bash -s -- \
  --token <CF_API_TOKEN> \
  --domain <DOMAIN> \
  --comment <MACHINE_ID> \
  --stack auto
```

### 参数

| 参数 | 必填 | 说明 |
|------|------|------|
| `--token` | ✅ | Cloudflare API Token（需绑定对应域名的 DNS 编辑权限） |
| `--domain` / `--domains` | ✅ | 要解析的域名；可重复传入，也可用逗号或空白分隔 |
| `--comment` | ❌ | DNS 记录标识（多机器共享域名时各自不同） |
| `--stack` | ❌ | 解析栈：`auto`(默认) / `v4` / `v6` / `dual` |
| `--ip` / `--ips` | ❌ | 指定要解析的 IP；可重复传入，也可用逗号或空白分隔 |
| `--interval` | ❌ | IP 检测间隔秒数（默认 10） |

### `--stack` 说明

| 值 | 行为 |
|----|------|
| `auto` | 自动检测本机 v4/v6 可用性，能拿到哪个就解析哪个；单栈机器不会刷错误日志 |
| `v4` | 只维护 A 记录 |
| `v6` | 只维护 AAAA 记录 |
| `dual` | 同时维护 A 和 AAAA；任一族持续失败会打告警日志 |

## 多 IP 解析

不传 `--ip/--ips` 时，程序保持原来的 DDNS 行为：自动检测本机公网 IPv4 / IPv6，并维护对应记录。  
传入 `--ip/--ips` 后，程序会按指定列表精确同步同一 `comment` 下的 DNS 记录：缺少的会创建，变更的会更新，多余的会删除。

```bash
# 同一个域名解析到多个 IPv4
python3 cf-ddns.py --token xxxxx --domain dx.example.com --comment hk-node --ips 1.1.1.1,2.2.2.2

# IPv4 + IPv6 混合解析
python3 cf-ddns.py --token xxxxx --domain dx.example.com --comment hk-node --stack dual \
  --ip 1.1.1.1 --ip 2.2.2.2 --ip 2001:db8::1
```

多机器共享同一域名时，建议每台机器使用不同的 `--comment`，这样只会同步自己那一组记录，不会影响其他机器。不传 `--comment` 时，显式多 IP 模式会把该域名下匹配类型的记录当作本实例管理。

## 多域名解析

多个域名可以重复传入 `--domain`，同一套 IP / 栈配置会应用到所有域名：

```bash
python3 cf-ddns.py --token xxxxx \
  --domain lt.wokankanduodingji.com \
  --domain lt.swfl.uk
```

## 管理命令

```bash
systemctl status cf-ddns    # 查看状态
journalctl -u cf-ddns -f    # 查看日志
systemctl restart cf-ddns   # 重启
systemctl stop cf-ddns      # 停止
```

## 卸载

```bash
systemctl stop cf-ddns && systemctl disable cf-ddns && rm -rf /opt/cf-ddns /etc/systemd/system/cf-ddns.service && systemctl daemon-reload
```
