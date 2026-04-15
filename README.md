# CF-DDNS

生产级 Cloudflare 聚合 DDNS 守护进程。

多台机器可通过 DNS 记录的 `comment` 字段各自管理自己的 A 记录，共享同一域名。

## 特性

- 通过 Cloudflare `comment.exact` 过滤，多机器共享域名互不干扰
- Zone ID 自动从域名查询，只需提供 API Token 和域名
- 多 IP 检查源自动切换
- HTTP 重试 + 指数退避 + API 限流处理
- systemd 集成（Restart=always）
- 零第三方依赖（纯 Python 3 标准库）

## 一键安装

```bash
curl -fsSL https://raw.githubusercontent.com/studyforever1164/cf-ddns/main/install.sh | bash -s -- \
  --token <CF_API_TOKEN> \
  --domain <DOMAIN> \
  --comment <MACHINE_ID>
```

### 参数

| 参数 | 必填 | 说明 |
|------|------|------|
| `--token` | ✅ | Cloudflare API Token（需绑定对应域名的 DNS 编辑权限） |
| `--domain` | ✅ | 要解析的域名，如 `dx.example.com` |
| `--comment` | ❌ | DNS 记录标识（默认用 hostname，多机器需不同） |
| `--interval` | ❌ | IP 检测间隔秒数（默认 10） |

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
