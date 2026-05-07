#!/usr/bin/env python3
"""
CF-DDNS — 生产级 Cloudflare 聚合 DDNS 守护进程（支持 IPv4 / IPv6 / 双栈）

特性：
  - 通过 Cloudflare DNS 记录的 comment 字段区分不同机器
  - 多台机器可解析到同一域名（各自管理自己的 A / AAAA 记录）
  - 支持 IPv4 (A)、IPv6 (AAAA) 及双栈
  - 自动重试 + 指数退避
  - systemd 集成（日志输出到 journalctl）
  - 零第三方依赖（纯 Python 3 标准库）

用法：
  python3 cf-ddns.py --token <CF_TOKEN> --domain <DOMAIN> [--comment <ID>] \\
                     [--stack auto|v4|v6|dual] [--interval 10]

  Token 需绑定对应域名的 DNS 编辑权限，Zone ID 自动从域名查询
"""

import argparse
import ipaddress
import json
import logging
import signal
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

__version__ = "1.1.0"

# ===== 配置 =====
# IPv4 / IPv6 各自的检查源（尽量用强制对应族的站点）
IPV4_CHECK_URLS = [
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://checkip.amazonaws.com",
    "https://ifconfig.me/ip",
]
IPV6_CHECK_URLS = [
    "https://api6.ipify.org",
    "https://ipv6.icanhazip.com",
    "https://v6.ident.me",
]

CF_API_BASE = "https://api.cloudflare.com/client/v4"
MAX_RETRIES = 3
RETRY_BASE_DELAY = 2  # 秒，指数退避基数
IP_FETCH_TIMEOUT = 5

# 地址族 → 记录类型
RECORD_TYPES = {
    "v4": "A",
    "v6": "AAAA",
}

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


def _fetch_ip(url, timeout=IP_FETCH_TIMEOUT):
    """轻量拉取纯文本 IP（不走 http_request，不需要 JSON 解析 / 重试）"""
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8").strip()
    except Exception:
        return None


def get_public_ipv4():
    """获取公网 IPv4，任一源成功即返回"""
    for url in IPV4_CHECK_URLS:
        ip = _fetch_ip(url)
        if not ip:
            continue
        try:
            addr = ipaddress.ip_address(ip)
            if isinstance(addr, ipaddress.IPv4Address) and not addr.is_private and not addr.is_loopback:
                return str(addr)
        except ValueError:
            continue
    return None


def get_public_ipv6():
    """获取公网 IPv6，任一源成功即返回（要求全球单播）"""
    for url in IPV6_CHECK_URLS:
        ip = _fetch_ip(url)
        if not ip:
            continue
        try:
            addr = ipaddress.ip_address(ip)
            if (
                isinstance(addr, ipaddress.IPv6Address)
                and addr.is_global
                and not addr.is_link_local
                and not addr.is_loopback
            ):
                return str(addr)
        except ValueError:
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


def find_my_record(token, zone_id, domain, comment, record_type):
    """按 (name, type, comment) 查找本机记录"""
    params = {"type": record_type, "name": domain}
    if comment:
        params["comment.exact"] = comment
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records?{urllib.parse.urlencode(params)}"
    result = http_request(url, headers=cf_headers(token))
    if result and result.get("success") and result.get("result"):
        return result["result"][0]
    return None


def create_record(token, zone_id, domain, ip, comment, record_type):
    """创建新记录（A 或 AAAA）"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records"
    data = {
        "type": record_type,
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
        logger.info(f"✓ 创建 {record_type} 成功: {domain} → {ip} (comment={comment or '无'}, id={record_id})")
        return record_id
    logger.error(f"✗ 创建 {record_type} 失败: {result}")
    return None


def update_record(token, zone_id, record_id, domain, ip, comment, record_type):
    """更新已有记录"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records/{record_id}"
    data = {
        "type": record_type,
        "name": domain,
        "content": ip,
        "ttl": 60,
        "proxied": False,
    }
    if comment:
        data["comment"] = comment
    result = http_request(url, method="PUT", data=data, headers=cf_headers(token))
    if result and result.get("success"):
        logger.info(f"✓ 更新 {record_type} 成功: {domain} → {ip} (comment={comment or '无'})")
        return True
    logger.error(f"✗ 更新 {record_type} 失败: {result}")
    return False


def delete_record(token, zone_id, record_id):
    """删除记录（清理用，当前未在主循环调用）"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records/{record_id}"
    result = http_request(url, method="DELETE", headers=cf_headers(token))
    if result and result.get("success"):
        logger.info(f"✓ 已删除记录 {record_id}")
        return True
    return False


# ===== 单个地址族的同步逻辑 =====

class FamilyState:
    """维护一个地址族（v4/v6）的本地状态"""

    __slots__ = ("family", "record_type", "fetcher", "record_id", "last_ip",
                 "consecutive_fetch_fail", "disabled", "required")

    def __init__(self, family, fetcher, required):
        self.family = family                       # "v4" / "v6"
        self.record_type = RECORD_TYPES[family]    # "A" / "AAAA"
        self.fetcher = fetcher                     # get_public_ipv4 / get_public_ipv6
        self.record_id = None
        self.last_ip = None
        self.consecutive_fetch_fail = 0
        self.disabled = False                      # auto 模式下探测不到时临时禁用
        self.required = required                   # 显式指定 (v4/v6/dual) 时必须成功


def sync_family(state, token, zone_id, domain, comment):
    """同步单个地址族的记录"""
    ip = state.fetcher()

    if not ip:
        state.consecutive_fetch_fail += 1
        if state.required:
            # 显式要求的族失败要告警（只在关键次数打印，避免刷屏）
            if state.consecutive_fetch_fail in (1, 5, 30) or state.consecutive_fetch_fail % 60 == 0:
                logger.warning(
                    f"[{state.family}] 获取公网 IP 失败（第 {state.consecutive_fetch_fail} 次）"
                )
        else:
            # auto 模式：连续失败多次就安静禁用
            if state.consecutive_fetch_fail == 3 and not state.disabled:
                logger.info(f"[{state.family}] 未检测到可用地址，auto 模式下暂停该族同步")
                state.disabled = True
        return

    if state.disabled:
        logger.info(f"[{state.family}] 检测到地址族重新可用，恢复同步")
        state.disabled = False

    state.consecutive_fetch_fail = 0

    if ip == state.last_ip:
        return

    logger.info(f"[{state.family}] IP 变化: {state.last_ip or '(首次)'} → {ip}")

    if state.record_id:
        if update_record(token, zone_id, state.record_id, domain, ip, comment, state.record_type):
            state.last_ip = ip
        else:
            # 记录可能已被删除，清空 ID 下轮重建
            state.record_id = None
    else:
        new_id = create_record(token, zone_id, domain, ip, comment, state.record_type)
        if new_id:
            state.record_id = new_id
            state.last_ip = ip


# ===== 主循环 =====

def run_ddns(token, domain, comment, interval, stack):
    logger.info(f"CF-DDNS v{__version__} 启动")
    logger.info(f"  域名: {domain}")
    logger.info(f"  标识: {comment or '(无, 普通DDNS模式)'}")
    logger.info(f"  栈:   {stack}")
    logger.info(f"  间隔: {interval}s")

    wants_v4 = stack in ("v4", "dual", "auto")
    wants_v6 = stack in ("v6", "dual", "auto")
    required_v4 = stack in ("v4", "dual")
    required_v6 = stack in ("v6", "dual")

    states = []
    if wants_v4:
        states.append(FamilyState("v4", get_public_ipv4, required_v4))
    if wants_v6:
        states.append(FamilyState("v6", get_public_ipv6, required_v6))

    # auto 模式启动探测
    if stack == "auto":
        v4 = get_public_ipv4()
        v6 = get_public_ipv6()
        if not v4 and not v6:
            logger.warning("auto 模式：启动时 v4 / v6 均未检测到，将在运行中继续尝试")
        else:
            logger.info(f"  启动探测: v4={v4 or '无'}, v6={v6 or '无'}")

    zone_id = get_zone_id(token, domain)
    if not zone_id:
        logger.error("无法获取 Zone ID，退出")
        sys.exit(1)

    # 启动时查找已有记录
    for st in states:
        existing = find_my_record(token, zone_id, domain, comment, st.record_type)
        if existing:
            st.record_id = existing["id"]
            st.last_ip = existing["content"]
            logger.info(f"  已有 {st.record_type} 记录: {domain} → {st.last_ip} (id={st.record_id})")

    while running:
        try:
            for st in states:
                if not running:
                    break
                sync_family(st, token, zone_id, domain, comment)
        except Exception as e:
            logger.error(f"未预期的错误: {e}", exc_info=True)

        # 可中断 sleep
        for _ in range(interval):
            if not running:
                break
            time.sleep(1)

    logger.info("CF-DDNS 已停止")


# ===== 入口 =====

def main():
    parser = argparse.ArgumentParser(
        description="CF-DDNS — Cloudflare 聚合 DDNS 守护进程（IPv4 / IPv6 / 双栈）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
  %(prog)s --token xxxxx --domain dx.example.com
  %(prog)s --token xxxxx --domain dx.example.com --stack dual --comment hk-node
  %(prog)s --token xxxxx --domain dx.example.com --stack v6 --interval 15

--stack 取值：
  auto  (默认) 自动检测，能拿到什么就解析什么（单栈机器友好）
  v4         仅解析 A 记录
  v6         仅解析 AAAA 记录
  dual       同时维护 A 与 AAAA（两个族都必须能拿到）
        """,
    )
    parser.add_argument("--token", required=True, help="Cloudflare API Token")
    parser.add_argument("--domain", required=True, help="要解析的域名 (如 dx.example.com)")
    parser.add_argument(
        "--comment",
        default=None,
        help="DNS 记录标识（多机器共享域名时各自不同；不传则为普通 DDNS 模式）",
    )
    parser.add_argument(
        "--stack",
        choices=["auto", "v4", "v6", "dual"],
        default="auto",
        help="解析栈：auto(默认) / v4 / v6 / dual",
    )
    parser.add_argument("--interval", type=int, default=10, help="IP 检测间隔秒数 (默认 10)")
    parser.add_argument("--version", action="version", version=f"cf-ddns {__version__}")

    args = parser.parse_args()

    run_ddns(
        token=args.token,
        domain=args.domain,
        comment=args.comment or "",
        interval=args.interval,
        stack=args.stack,
    )


if __name__ == "__main__":
    main()
