#!/usr/bin/env python3
"""
GFW Probe — GFW 封锁检测守护进程

在 GCP 服务器上运行，每隔 N 分钟对国内 31 省三网探测节点做 TCP 连接测试。
如果服务器 IP 被 GFW 封锁，TCP 握手回包 (SYN-ACK) 将被丢弃导致超时。
测试结果上报至控制台面板，实现 GFW 封锁可视化。

用法:
  python3 gfw-probe.py --console-url <URL> --probe-key <KEY> --node-id <ID> [--interval 300]

依赖: 纯 Python 3 标准库，零第三方依赖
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
from concurrent.futures import ThreadPoolExecutor, as_completed

__version__ = "1.0.0"

# ===== 日志 =====
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger("gfw-probe")

# ===== 全局 =====
running = True


def handle_signal(signum, frame):
    global running
    logger.info(f"收到信号 {signum}，正在退出...")
    running = False


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)

# ===== 三网探测节点 =====
# 格式: {省份代码: (省份名, 联通域名, 移动域名, 电信域名)}
# 所有端口均为 80
PROVINCES = {
    "bj": "北京", "tj": "天津", "sh": "上海", "cq": "重庆",
    "he": "河北", "sx": "山西", "ln": "辽宁", "jl": "吉林", "hl": "黑龙江",
    "js": "江苏", "zj": "浙江", "ah": "安徽", "fj": "福建", "jx": "江西",
    "sd": "山东", "ha": "河南", "hb": "湖北", "hn": "湖南", "gd": "广东",
    "hi": "海南", "sc": "四川", "gz": "贵州", "yn": "云南", "sn": "陕西",
    "gs": "甘肃", "qh": "青海", "nm": "内蒙古", "gx": "广西", "xz": "西藏",
    "nx": "宁夏", "xj": "新疆",
}

ISPS = ["cu", "cm", "ct"]  # 联通、移动、电信
PROBE_PORT = 80


def build_endpoint(province_code, isp):
    """构建探测域名"""
    return f"{province_code}-{isp}-v4.ip.zstaticcdn.com"


# ===== IP 检测 =====
IP_CHECK_URLS = [
    "https://api.ipify.org",
    "https://ip.3322.net",
    "https://ifconfig.me/ip",
    "https://checkip.amazonaws.com",
]


def get_public_ip():
    """获取本机公网 IP"""
    for url in IP_CHECK_URLS:
        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=5) as resp:
                ip = resp.read().decode("utf-8").strip()
                parts = ip.split(".")
                if len(parts) == 4 and all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
                    return ip
        except Exception:
            continue
    return None


# ===== TCP 测试 =====

def tcp_test(host, port=80, timeout=3):
    """
    对单个 host:port 做 TCP 连接测试
    返回 (status, latency_ms)
    status: 1=open, 0=timeout/failed
    """
    try:
        start = time.time()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        result = sock.connect_ex((host, port))
        latency = round((time.time() - start) * 1000, 1)
        sock.close()
        if result == 0:
            return (1, latency)
        else:
            return (0, round(timeout * 1000, 1))
    except socket.timeout:
        return (0, round(timeout * 1000, 1))
    except socket.gaierror:
        # DNS 解析失败
        return (0, -1)
    except Exception:
        return (0, -1)


def run_all_tests(timeout=3):
    """
    并发测试所有省份×ISP，返回结果字典
    {
      "bj": {"cu": [1, 45.2], "cm": [1, 62.0], "ct": [0, 3000.0]},
      ...
    }
    """
    tasks = []
    results = {}

    with ThreadPoolExecutor(max_workers=50) as executor:
        future_map = {}
        for code in PROVINCES:
            for isp in ISPS:
                host = build_endpoint(code, isp)
                future = executor.submit(tcp_test, host, PROBE_PORT, timeout)
                future_map[future] = (code, isp)

        for future in as_completed(future_map):
            code, isp = future_map[future]
            try:
                status, latency = future.result()
            except Exception:
                status, latency = 0, -1
            if code not in results:
                results[code] = {}
            results[code][isp] = [status, latency]

    return results


# ===== 上报 =====

def report_to_console(console_url, probe_key, node_id, ip, results):
    """将检测结果上报至控制台，返回 (success, action_data)"""
    # 统计
    total = open_count = timeout_count = 0
    for code in results:
        for isp in results[code]:
            total += 1
            if results[code][isp][0] == 1:
                open_count += 1
            else:
                timeout_count += 1

    payload = {
        "node_id": node_id,
        "ip": ip or "unknown",
        "ts": int(time.time()),
        "total": total,
        "open": open_count,
        "timeout": timeout_count,
        "r": results,
    }

    url = f"{console_url.rstrip('/')}/api/probe/report"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Probe-Key": probe_key,
    }

    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                if resp_data.get("success"):
                    action = resp_data.get("action")
                    if action == "rotated":
                        logger.info(f"✓ 上报成功: {open_count}/{total} 通 — IP 被墙，控制台已自动换IP")
                        logger.info(f"  旧IP: {resp_data.get('old_ip')} → 新IP: {resp_data.get('new_ip')}")
                        return True, resp_data
                    elif action == "rotate_failed":
                        logger.warning(f"✓ 上报成功: {open_count}/{total} 通 — 自动换IP失败: {resp_data.get('error')}")
                        return True, resp_data
                    else:
                        logger.info(f"✓ 上报成功: {open_count}/{total} 通")
                        return True, None
                else:
                    logger.warning(f"上报返回错误: {resp_data}")
                    return False, None
        except Exception as e:
            if attempt < 2:
                delay = 2 ** (attempt + 1)
                logger.warning(f"上报失败，{delay}s 后重试 ({attempt + 1}/3): {e}")
                time.sleep(delay)
            else:
                logger.error(f"上报失败（已重试 3 次）: {e}")
                return False, None
    return False, None


# ===== 主循环 =====

def main():
    parser = argparse.ArgumentParser(description="GFW Probe — GFW 封锁检测守护进程")
    parser.add_argument("--console-url", required=True, help="控制台 URL (如 https://gcpnode.vercel.app)")
    parser.add_argument("--probe-key", required=True, help="上报密钥 (与控制台一致)")
    parser.add_argument("--node-id", required=True, help="节点标识 (如 gcp1)")
    parser.add_argument("--interval", type=int, default=300, help="检测间隔秒数 (默认 300)")
    parser.add_argument("--timeout", type=float, default=3, help="TCP 超时秒数 (默认 3)")
    args = parser.parse_args()

    logger.info(f"GFW Probe v{__version__} 启动")
    logger.info(f"  节点: {args.node_id}")
    logger.info(f"  控制台: {args.console_url}")
    logger.info(f"  间隔: {args.interval}s")
    logger.info(f"  超时: {args.timeout}s")
    logger.info(f"  探测: {len(PROVINCES)} 省 × {len(ISPS)} ISP = {len(PROVINCES) * len(ISPS)} 端点")

    ip = get_public_ip()
    logger.info(f"  公网 IP: {ip or '未知'}")

    round_num = 0
    while running:
        round_num += 1
        logger.info(f"--- 第 {round_num} 轮检测 ---")

        start = time.time()
        results = run_all_tests(timeout=args.timeout)
        elapsed = round(time.time() - start, 1)

        # 统计
        open_count = sum(1 for c in results for i in results[c] if results[c][i][0] == 1)
        total = sum(1 for c in results for i in results[c])
        logger.info(f"检测完成: {open_count}/{total} 通 ({elapsed}s)")

        # 定期刷新 IP（可能换过 IP）
        if round_num % 12 == 1:  # 每小时刷新一次
            new_ip = get_public_ip()
            if new_ip and new_ip != ip:
                logger.info(f"IP 变更: {ip} → {new_ip}")
                ip = new_ip

        # 上报
        success, action_data = report_to_console(args.console_url, args.probe_key, args.node_id, ip, results)

        # 处理自动换IP响应
        if action_data and action_data.get("action") == "rotated":
            logger.info("等待 30 秒让新 IP 生效...")
            for _ in range(30):
                if not running:
                    break
                time.sleep(1)
            if running:
                new_ip = get_public_ip()
                if new_ip:
                    logger.info(f"新 IP 确认: {new_ip}")
                    ip = new_ip
                # 立即重新检测新 IP
                logger.info("--- 换IP后立即重新检测 ---")
                results2 = run_all_tests(timeout=args.timeout)
                open2 = sum(1 for c in results2 for i in results2[c] if results2[c][i][0] == 1)
                total2 = sum(1 for c in results2 for i in results2[c])
                logger.info(f"重新检测: {open2}/{total2} 通")
                report_to_console(args.console_url, args.probe_key, args.node_id, ip, results2)

        # 等待下一轮
        for _ in range(args.interval):
            if not running:
                break
            time.sleep(1)

    logger.info("GFW Probe 已退出")


if __name__ == "__main__":
    main()
