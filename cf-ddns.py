#!/usr/bin/env python3
"""
CF-DDNS — 生产级 Cloudflare 聚合 DDNS 守护进程

特性：
  - 通过 Cloudflare DNS 记录的 comment 字段区分不同机器
  - 多台机器可解析到同一域名（各自管理自己的 A 记录）
  - 自动重试 + 指数退避
  - systemd 集成（日志输出到 journalctl）
  - 零第三方依赖（纯 Python 3 标准库）

用法：
  python3 cf-ddns.py --token <CF_TOKEN> --domain <DOMAIN> [--comment <ID>] [--interval 10]

  Token 需绑定对应域名的 DNS 编辑权限，Zone ID 自动从域名查询
"""

import argparse
import json
import logging
import os
import signal
import socket
import sys
import time
import urllib.error
import urllib.request

__version__ = "1.0.0"

# ===== 配置 =====
IP_CHECK_URLS = [
    "https://api.ipify.org",
    "https://ip.3322.net",
    "https://ifconfig.me/ip",
    "https://checkip.amazonaws.com",
]
CF_API_BASE = "https://api.cloudflare.com/client/v4"
MAX_RETRIES = 3
RETRY_BASE_DELAY = 2  # 秒，指数退避基数

# ===== 日志 =====
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("cf-ddns")

# ===== 全局状态 =====
running = True


def handle_signal(signum, frame):
    global running
    logger.info(f"收到信号 {signum}，正在退出...")
    running = False


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)


# ===== 工具函数 =====

def http_request(url, method="GET", data=None, headers=None, timeout=10):
    """统一 HTTP 请求，带重试"""
    if headers is None:
        headers = {}
    for attempt in range(MAX_RETRIES):
        try:
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            error_body = ""
            try:
                error_body = e.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if e.code == 429:
                # API 限流，等待更久
                delay = RETRY_BASE_DELAY * (2 ** attempt) * 3
                logger.warning(f"API 限流 (429)，等待 {delay}s 重试 ({attempt + 1}/{MAX_RETRIES})")
                time.sleep(delay)
                continue
            if attempt < MAX_RETRIES - 1 and e.code >= 500:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(f"HTTP {e.code}，{delay}s 后重试 ({attempt + 1}/{MAX_RETRIES}): {error_body[:200]}")
                time.sleep(delay)
                continue
            logger.error(f"HTTP {e.code}: {error_body[:500]}")
            return None
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            if attempt < MAX_RETRIES - 1:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                logger.warning(f"网络错误，{delay}s 后重试 ({attempt + 1}/{MAX_RETRIES}): {e}")
                time.sleep(delay)
                continue
            logger.error(f"网络请求失败（已重试 {MAX_RETRIES} 次）: {e}")
            return None
    return None


def get_public_ip():
    """从多个源获取公网 IP，任一成功即返回"""
    for url in IP_CHECK_URLS:
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=5) as resp:
                ip = resp.read().decode("utf-8").strip()
                # 简单验证 IP 格式
                parts = ip.split(".")
                if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
                    return ip
        except Exception:
            continue
    return None


def cf_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


# ===== Cloudflare DNS 操作 =====

def get_zone_id(token, domain):
    """从域名自动查询 Zone ID（取根域）"""
    # 取根域：a.b.example.com → example.com
    parts = domain.split('.')
    root_domain = '.'.join(parts[-2:]) if len(parts) >= 2 else domain
    url = f"{CF_API_BASE}/zones?name={root_domain}&status=active"
    result = http_request(url, headers=cf_headers(token))
    if result and result.get('success') and result.get('result'):
        zone_id = result['result'][0]['id']
        logger.info(f"  Zone ID: {zone_id} (from {root_domain})")
        return zone_id
    logger.error(f"无法获取 {root_domain} 的 Zone ID，请检查 Token 权限")
    return None


def find_my_record(token, zone_id, domain, comment):
    """查找属于本机的 DNS 记录（有 comment 按 comment 匹配，无 comment 按域名匹配）"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records?type=A&name={domain}"
    if comment:
        url += f"&comment.exact={urllib.request.quote(comment)}"
    result = http_request(url, headers=cf_headers(token))
    if result and result.get("success") and result.get("result"):
        return result["result"][0]
    return None


def create_record(token, zone_id, domain, ip, comment):
    """创建新的 A 记录"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records"
    data = {
        "type": "A",
        "name": domain,
        "content": ip,
        "ttl": 60,
        "proxied": False,
    }
    if comment:
        data["comment"] = comment
    result = http_request(url, method="POST", data=data, headers=cf_headers(token))
    if result and result.get("success"):
        record_id = result["result"]["id"]
        logger.info(f"✓ 创建记录成功: {domain} → {ip} (comment={comment or '无'}, id={record_id})")
        return record_id
    logger.error(f"✗ 创建记录失败: {result}")
    return None


def update_record(token, zone_id, record_id, domain, ip, comment):
    """更新已有 A 记录"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records/{record_id}"
    data = {
        "type": "A",
        "name": domain,
        "content": ip,
        "ttl": 60,
        "proxied": False,
    }
    if comment:
        data["comment"] = comment
    result = http_request(url, method="PUT", data=data, headers=cf_headers(token))
    if result and result.get("success"):
        logger.info(f"✓ 更新记录成功: {domain} → {ip} (comment={comment or '无'})")
        return True
    logger.error(f"✗ 更新记录失败: {result}")
    return False


def delete_record(token, zone_id, record_id):
    """删除 DNS 记录（清理用）"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records/{record_id}"
    result = http_request(url, method="DELETE", headers=cf_headers(token))
    if result and result.get("success"):
        logger.info(f"✓ 已删除记录 {record_id}")
        return True
    return False


# ===== 主循环 =====

def run_ddns(token, domain, comment, interval):
    """DDNS 主循环"""
    logger.info(f"CF-DDNS v{__version__} 启动")
    logger.info(f"  域名: {domain}")
    logger.info(f"  标识: {comment or '(无, 普通DDNS模式)'}")
    logger.info(f"  间隔: {interval}s")

    # 自动获取 Zone ID
    zone_id = get_zone_id(token, domain)
    if not zone_id:
        logger.error("无法获取 Zone ID，退出")
        sys.exit(1)

    last_ip = None
    record_id = None
    consecutive_failures = 0

    # 启动时先查找已有记录
    existing = find_my_record(token, zone_id, domain, comment)
    if existing:
        record_id = existing["id"]
        last_ip = existing["content"]
        logger.info(f"  已有记录: {domain} → {last_ip} (id={record_id})")

    while running:
        try:
            ip = get_public_ip()
            if not ip:
                consecutive_failures += 1
                if consecutive_failures >= 5:
                    logger.error(f"连续 {consecutive_failures} 次获取 IP 失败")
                time.sleep(interval)
                continue

            consecutive_failures = 0

            if ip == last_ip:
                time.sleep(interval)
                continue

            logger.info(f"IP 变化: {last_ip or '(首次)'} → {ip}")

            if record_id:
                # 更新
                if update_record(token, zone_id, record_id, domain, ip, comment):
                    last_ip = ip
                else:
                    # 更新失败，可能记录被删了，清空 ID 下次重建
                    record_id = None
            else:
                # 创建
                new_id = create_record(token, zone_id, domain, ip, comment)
                if new_id:
                    record_id = new_id
                    last_ip = ip

        except Exception as e:
            logger.error(f"未预期的错误: {e}", exc_info=True)

        time.sleep(interval)

    logger.info("CF-DDNS 已停止")


# ===== 入口 =====

def main():
    parser = argparse.ArgumentParser(
        description="CF-DDNS — Cloudflare 聚合 DDNS 守护进程",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  %(prog)s --token xxxxx --domain dx.example.com
  %(prog)s --token xxxxx --domain dx.example.com --comment my-hk-node --interval 15
        """,
    )
    parser.add_argument("--token", required=True, help="Cloudflare API Token")
    parser.add_argument("--domain", required=True, help="要解析的域名 (如 dx.example.com)")
    parser.add_argument(
        "--comment",
        default=None,
        help="DNS 记录标识 (默认使用 hostname，多机器共享域名时各自不同)",
    )
    parser.add_argument("--interval", type=int, default=10, help="IP 检测间隔秒数 (默认 10)")
    parser.add_argument("--version", action="version", version=f"cf-ddns {__version__}")

    args = parser.parse_args()

    run_ddns(
        token=args.token,
        domain=args.domain,
        comment=args.comment or "",
        interval=args.interval,
    )


if __name__ == "__main__":
    main()
