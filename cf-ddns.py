#!/usr/bin/env python3
"""
CF-DDNS — 生产级 Cloudflare 聚合 DDNS 守护进程（支持 IPv4 / IPv6 / 双栈）

特性：
  - 通过 Cloudflare DNS 记录的 comment 字段区分不同机器
  - 多台机器可解析到同一域名（各自管理自己的 A / AAAA 记录）
  - 支持同时维护多个域名
  - 支持 IPv4 (A)、IPv6 (AAAA) 及双栈
  - 支持显式指定多个 IP，同时解析为多条 A / AAAA 记录
  - 自动重试 + 指数退避
  - systemd 集成（日志输出到 journalctl）
  - 零第三方依赖（纯 Python 3 标准库）

用法：
  python3 cf-ddns.py --token <CF_TOKEN> --domain <DOMAIN> [--comment <ID>] \\
                     [--stack auto|v4|v6|dual] [--ip <IP>] [--interval 10]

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

__version__ = "1.3.0"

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


def get_public_ipv4_list():
    """获取公网 IPv4 列表（自动检测模式当前只能可靠获取一个出口地址）"""
    ip = get_public_ipv4()
    return [ip] if ip else []


def get_public_ipv6_list():
    """获取公网 IPv6 列表（自动检测模式当前只能可靠获取一个出口地址）"""
    ip = get_public_ipv6()
    return [ip] if ip else []


def normalize_ip_values(values, family=None):
    """校验并去重 IP 列表，保持传入顺序"""
    normalized = []
    seen = set()
    for value in values or []:
        if not value:
            continue
        try:
            addr = ipaddress.ip_address(value)
        except ValueError:
            logger.warning(f"忽略无效 IP: {value}")
            continue
        if family == "v4" and not isinstance(addr, ipaddress.IPv4Address):
            continue
        if family == "v6" and not isinstance(addr, ipaddress.IPv6Address):
            continue
        ip = str(addr)
        if ip not in seen:
            seen.add(ip)
            normalized.append(ip)
    return normalized


def parse_configured_ips(values):
    """解析 --ip/--ips 参数，支持重复传入、逗号或空白分隔"""
    grouped = {"v4": [], "v6": []}
    seen = set()
    for raw in values or []:
        for item in raw.replace(",", " ").split():
            try:
                addr = ipaddress.ip_address(item)
            except ValueError as e:
                raise ValueError(f"无效 IP: {item}") from e
            ip = str(addr)
            if ip in seen:
                continue
            seen.add(ip)
            family = "v4" if isinstance(addr, ipaddress.IPv4Address) else "v6"
            grouped[family].append(ip)
    return grouped


def parse_domains(values):
    """解析 --domain/--domains 参数，支持重复传入、逗号或空白分隔"""
    domains = []
    seen = set()
    for raw in values or []:
        for item in raw.replace(",", " ").split():
            domain = item.strip().strip(".").lower()
            if not domain:
                continue
            if "." not in domain:
                raise ValueError(f"无效域名: {item}")
            if domain not in seen:
                seen.add(domain)
                domains.append(domain)
    return domains


def format_ip_list(ips):
    return ", ".join(ips) if ips else "无"


def make_static_fetcher(ips):
    """返回固定 IP 列表的 fetcher，用于显式多 IP 解析"""
    configured = list(ips)

    def fetch():
        return list(configured)

    return fetch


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


def find_my_records(token, zone_id, domain, comment, record_type):
    """按 (name, type, comment) 查找本机管理的一组记录"""
    records = []
    page = 1
    per_page = 100

    while True:
        params = {
            "type": record_type,
            "name": domain,
            "page": page,
            "per_page": per_page,
        }
        if comment:
            params["comment.exact"] = comment
        url = f"{CF_API_BASE}/zones/{zone_id}/dns_records?{urllib.parse.urlencode(params)}"
        result = http_request(url, headers=cf_headers(token))
        if not result or not result.get("success"):
            return records

        batch = result.get("result") or []
        records.extend(batch)

        info = result.get("result_info") or {}
        total_pages = info.get("total_pages") or 1
        if page >= total_pages or len(batch) < per_page:
            break
        page += 1

    return records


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
    """删除记录（用于精确同步显式指定的 IP 列表）"""
    url = f"{CF_API_BASE}/zones/{zone_id}/dns_records/{record_id}"
    result = http_request(url, method="DELETE", headers=cf_headers(token))
    if result and result.get("success"):
        logger.info(f"✓ 已删除记录 {record_id}")
        return True
    return False


# ===== 单个地址族的同步逻辑 =====

class FamilyState:
    """维护一个地址族（v4/v6）的本地状态"""

    __slots__ = ("family", "record_type", "fetcher", "record_ids_by_ip", "last_ips",
                 "consecutive_fetch_fail", "disabled", "required", "prune_stale")

    def __init__(self, family, fetcher, required, prune_stale=False):
        self.family = family                       # "v4" / "v6"
        self.record_type = RECORD_TYPES[family]    # "A" / "AAAA"
        self.fetcher = fetcher                     # 返回 IP 列表的函数
        self.record_ids_by_ip = {}
        self.last_ips = ()
        self.consecutive_fetch_fail = 0
        self.disabled = False                      # auto 模式下探测不到时临时禁用
        self.required = required                   # 显式指定 (v4/v6/dual) 时必须成功
        self.prune_stale = prune_stale             # 显式 --ip/--ips 时精确同步记录集合


def sync_family(state, token, zone_id, domain, comment):
    """同步单个地址族的记录"""
    ips = normalize_ip_values(state.fetcher(), state.family)

    if not ips:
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

    desired_ips = tuple(ips)
    if not state.prune_stale and len(desired_ips) == 1:
        if desired_ips == state.last_ips and desired_ips[0] in state.record_ids_by_ip:
            return
    elif desired_ips == state.last_ips and set(desired_ips) == set(state.record_ids_by_ip):
        return

    old_ips = format_ip_list(state.last_ips) if state.last_ips else "(首次)"
    logger.info(f"[{state.family}] IP 变化: {old_ips} → {format_ip_list(desired_ips)}")

    if not state.prune_stale and len(desired_ips) == 1:
        # 兼容旧的普通 DDNS 行为：自动检测模式只维护一条记录，不主动清理同名其他记录。
        desired_ip = desired_ips[0]
        if desired_ip in state.record_ids_by_ip:
            state.last_ips = desired_ips
            return

        if state.record_ids_by_ip:
            old_ip, record_id = next(iter(state.record_ids_by_ip.items()))
            if update_record(token, zone_id, record_id, domain, desired_ip, comment, state.record_type):
                del state.record_ids_by_ip[old_ip]
                state.record_ids_by_ip[desired_ip] = record_id
                state.last_ips = desired_ips
            else:
                del state.record_ids_by_ip[old_ip]
            return

        new_id = create_record(token, zone_id, domain, desired_ip, comment, state.record_type)
        if new_id:
            state.record_ids_by_ip[desired_ip] = new_id
            state.last_ips = desired_ips
        return

    desired_set = set(desired_ips)
    existing_ips = set(state.record_ids_by_ip)
    missing_ips = [ip for ip in desired_ips if ip not in existing_ips]
    stale_ips = [ip for ip in state.record_ids_by_ip if ip not in desired_set]
    ok = True

    while missing_ips and stale_ips:
        old_ip = stale_ips.pop(0)
        new_ip = missing_ips.pop(0)
        record_id = state.record_ids_by_ip[old_ip]
        if update_record(token, zone_id, record_id, domain, new_ip, comment, state.record_type):
            del state.record_ids_by_ip[old_ip]
            state.record_ids_by_ip[new_ip] = record_id
        else:
            ok = False

    for ip in missing_ips:
        new_id = create_record(token, zone_id, domain, ip, comment, state.record_type)
        if new_id:
            state.record_ids_by_ip[ip] = new_id
        else:
            ok = False

    for ip in stale_ips:
        record_id = state.record_ids_by_ip[ip]
        if delete_record(token, zone_id, record_id):
            del state.record_ids_by_ip[ip]
        else:
            ok = False

    if ok and set(state.record_ids_by_ip) == desired_set:
        state.last_ips = desired_ips


# ===== 主循环 =====

def build_family_states(wants_v4, wants_v6, required_v4, required_v6, configured_ips, has_configured_ips):
    """为单个域名创建独立的地址族状态"""
    states = []
    if has_configured_ips:
        if wants_v4 and configured_ips["v4"]:
            states.append(FamilyState("v4", make_static_fetcher(configured_ips["v4"]), required_v4, prune_stale=True))
        if wants_v6 and configured_ips["v6"]:
            states.append(FamilyState("v6", make_static_fetcher(configured_ips["v6"]), required_v6, prune_stale=True))
    else:
        if wants_v4:
            states.append(FamilyState("v4", get_public_ipv4_list, required_v4))
        if wants_v6:
            states.append(FamilyState("v6", get_public_ipv6_list, required_v6))
    return states


def load_existing_records(token, zone_id, domain, comment, states):
    """启动时读取某个域名已存在的记录"""
    for st in states:
        existing = find_my_records(token, zone_id, domain, comment, st.record_type)
        state_ids = st.record_ids_by_ip
        for record in existing:
            content = record.get("content")
            record_id = record.get("id")
            if not content or not record_id:
                continue
            if content in state_ids:
                logger.warning(f"  发现重复 {st.record_type} 记录: {domain} → {content} (id={record_id})")
                continue
            state_ids[content] = record_id
        if st.record_ids_by_ip:
            st.last_ips = tuple(st.record_ids_by_ip)
            logger.info(
                f"  已有 {st.record_type} 记录: {domain} → "
                f"{format_ip_list(st.last_ips)} ({len(st.record_ids_by_ip)} 条)"
            )


def run_ddns(token, domains, comment, interval, stack, configured_ips=None):
    if isinstance(domains, str):
        domains = [domains]

    logger.info(f"CF-DDNS v{__version__} 启动")
    logger.info(f"  域名: {', '.join(domains)}")
    logger.info(f"  标识: {comment or '(无, 普通DDNS模式)'}")
    logger.info(f"  栈:   {stack}")
    logger.info(f"  间隔: {interval}s")

    configured_ips = configured_ips or {"v4": [], "v6": []}
    has_configured_ips = bool(configured_ips["v4"] or configured_ips["v6"])

    wants_v4 = stack in ("v4", "dual", "auto")
    wants_v6 = stack in ("v6", "dual", "auto")
    required_v4 = stack in ("v4", "dual")
    required_v6 = stack in ("v6", "dual")

    if has_configured_ips:
        if configured_ips["v4"] and not wants_v4:
            logger.error("--stack v6 不能同时指定 IPv4")
            sys.exit(2)
        if configured_ips["v6"] and not wants_v6:
            logger.error("--stack v4 不能同时指定 IPv6")
            sys.exit(2)
        if required_v4 and not configured_ips["v4"]:
            logger.error("--stack v4/dual 需要至少指定一个 IPv4")
            sys.exit(2)
        if required_v6 and not configured_ips["v6"]:
            logger.error("--stack v6/dual 需要至少指定一个 IPv6")
            sys.exit(2)
        logger.info(
            f"  指定 IP: v4={format_ip_list(configured_ips['v4'])}, "
            f"v6={format_ip_list(configured_ips['v6'])}"
        )
        if not comment:
            logger.warning("未设置 comment，显式 IP 模式会同步该域名下匹配类型的所有记录")

    # auto 模式启动探测
    if stack == "auto" and not has_configured_ips:
        v4 = get_public_ipv4()
        v6 = get_public_ipv6()
        if not v4 and not v6:
            logger.warning("auto 模式：启动时 v4 / v6 均未检测到，将在运行中继续尝试")
        else:
            logger.info(f"  启动探测: v4={v4 or '无'}, v6={v6 or '无'}")

    jobs = []
    for domain in domains:
        zone_id = get_zone_id(token, domain)
        if not zone_id:
            logger.error(f"无法获取 {domain} 的 Zone ID，退出")
            sys.exit(1)
        states = build_family_states(
            wants_v4=wants_v4,
            wants_v6=wants_v6,
            required_v4=required_v4,
            required_v6=required_v6,
            configured_ips=configured_ips,
            has_configured_ips=has_configured_ips,
        )
        load_existing_records(token, zone_id, domain, comment, states)
        jobs.append({"domain": domain, "zone_id": zone_id, "states": states})

    while running:
        try:
            for job in jobs:
                for st in job["states"]:
                    if not running:
                        break
                    sync_family(st, token, job["zone_id"], job["domain"], comment)
                if not running:
                    break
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
  %(prog)s --token xxxxx --domain lt.example.com --domain lt.example.net
  %(prog)s --token xxxxx --domain dx.example.com --stack dual --comment hk-node
  %(prog)s --token xxxxx --domain dx.example.com --ips 1.1.1.1,2.2.2.2 --comment hk-node
  %(prog)s --token xxxxx --domain dx.example.com --stack v6 --interval 15

--stack 取值：
  auto  (默认) 自动检测，能拿到什么就解析什么（单栈机器友好）
  v4         仅解析 A 记录
  v6         仅解析 AAAA 记录
  dual       同时维护 A 与 AAAA（两个族都必须能拿到）
        """,
    )
    parser.add_argument("--token", required=True, help="Cloudflare API Token")
    parser.add_argument(
        "--domain",
        action="append",
        default=[],
        help="要解析的域名，可重复传入，也支持逗号分隔 (如 dx.example.com)",
    )
    parser.add_argument(
        "--domains",
        action="append",
        default=[],
        help="多个要解析的域名，逗号或空白分隔；等同于多次 --domain",
    )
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
    parser.add_argument(
        "--ip",
        action="append",
        default=[],
        help="指定要解析的 IP，可重复传入，也支持逗号分隔；不传则自动检测本机公网 IP",
    )
    parser.add_argument(
        "--ips",
        action="append",
        default=[],
        help="指定多个要解析的 IP，逗号或空白分隔；等同于多次 --ip",
    )
    parser.add_argument("--interval", type=int, default=10, help="IP 检测间隔秒数 (默认 10)")
    parser.add_argument("--version", action="version", version=f"cf-ddns {__version__}")

    args = parser.parse_args()
    try:
        domains = parse_domains(args.domain + args.domains)
        configured_ips = parse_configured_ips(args.ip + args.ips)
    except ValueError as e:
        parser.error(str(e))
    if not domains:
        parser.error("至少需要指定一个有效域名")

    run_ddns(
        token=args.token,
        domains=domains,
        comment=args.comment or "",
        interval=args.interval,
        stack=args.stack,
        configured_ips=configured_ips,
    )


if __name__ == "__main__":
    main()
