#!/bin/bash
# ============================================================
#  CF-DDNS 安装脚本
#  用法: bash install-cf-ddns.sh --token <TOKEN> --domain <DOMAIN> [--domain <DOMAIN>] [--comment <ID>] [--ip <IP>] [--interval 10]
# ============================================================
set -e

REPO_RAW="https://raw.githubusercontent.com/studyforever1164/cf-ddns/main"
INSTALL_DIR="/opt/cf-ddns"
SERVICE_NAME="cf-ddns"

# 默认参数
CF_TOKEN=""
CF_DOMAINS=""
CF_COMMENT=""
CF_INTERVAL="10"
CF_STACK="auto"
CF_IPS=""

# 解析参数
while [[ $# -gt 0 ]]; do
    case $1 in
        --token)    CF_TOKEN="$2"; shift 2 ;;
        --domain|--domains)
            if [ -n "$CF_DOMAINS" ]; then
                CF_DOMAINS="${CF_DOMAINS},$2"
            else
                CF_DOMAINS="$2"
            fi
            shift 2
            ;;
        --comment)  CF_COMMENT="$2"; shift 2 ;;
        --ip|--ips)
            if [ -n "$CF_IPS" ]; then
                CF_IPS="${CF_IPS},$2"
            else
                CF_IPS="$2"
            fi
            shift 2
            ;;
        --interval) CF_INTERVAL="$2"; shift 2 ;;
        --stack)    CF_STACK="$2"; shift 2 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

if [ -z "$CF_TOKEN" ] || [ -z "$CF_DOMAINS" ]; then
    echo "用法: bash install-cf-ddns.sh --token <TOKEN> --domain <DOMAIN> [--domain <DOMAIN>] [--comment <ID>] [--stack auto|v4|v6|dual]"
    echo ""
    echo "参数:"
    echo "  --token     Cloudflare API Token (必需)"
    echo "  --domain    要解析的域名，可重复传入或逗号分隔 (必需)"
    echo "  --comment   DNS 记录标识 (可选, 不传则为普通DDNS模式)"
    echo "  --ip/--ips  指定要解析的 IP，可重复传入或逗号分隔 (可选)"
    echo "  --interval  检测间隔秒数 (默认 10)"
    echo "  --stack     解析栈 auto|v4|v6|dual (默认 auto)"
    exit 1
fi

case "$CF_STACK" in
    auto|v4|v6|dual) ;;
    *) echo "错误: --stack 只能是 auto|v4|v6|dual"; exit 1 ;;
esac

echo "===== CF-DDNS 安装开始 ====="

# 1. 检查/安装 Python3
echo ">>> 检查 Python3..."
if ! command -v python3 &>/dev/null; then
    echo ">>> Python3 未安装，正在安装..."
    if command -v apt-get &>/dev/null; then
        apt-get update -qq && apt-get install -y -qq python3
    elif command -v yum &>/dev/null; then
        yum install -y python3
    elif command -v dnf &>/dev/null; then
        dnf install -y python3
    elif command -v apk &>/dev/null; then
        apk add python3
    else
        echo "错误: 无法自动安装 Python3，请手动安装"
        exit 1
    fi
fi
echo ">>> Python3: $(python3 --version)"

# 2. 下载脚本
echo ">>> 下载 cf-ddns.py..."
mkdir -p "$INSTALL_DIR"
curl -fsSL "$REPO_RAW/cf-ddns.py" -o "$INSTALL_DIR/cf-ddns.py"
chmod +x "$INSTALL_DIR/cf-ddns.py"
echo ">>> 已下载到 $INSTALL_DIR/cf-ddns.py"

# 3. 构建 systemd 服务参数
COMMENT_ARG=""
if [ -n "$CF_COMMENT" ]; then
    COMMENT_ARG="--comment '$CF_COMMENT'"
fi
IP_ARG=""
if [ -n "$CF_IPS" ]; then
    IP_ARG="--ips '$CF_IPS'"
fi
DOMAIN_ARG="--domains '$CF_DOMAINS'"

# 4. 创建 systemd 服务
echo ">>> 创建 systemd 服务..."
cat > /etc/systemd/system/${SERVICE_NAME}.service <<SVCEOF
[Unit]
Description=CF-DDNS Cloudflare Aggregate DDNS Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/cf-ddns.py --token '${CF_TOKEN}' ${DOMAIN_ARG} ${COMMENT_ARG} ${IP_ARG} --stack ${CF_STACK} --interval ${CF_INTERVAL}
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=cf-ddns

[Install]
WantedBy=multi-user.target
SVCEOF

# 5. 启动服务
echo ">>> 启动服务..."
systemctl daemon-reload
systemctl enable ${SERVICE_NAME}
systemctl restart ${SERVICE_NAME}

echo ""
echo "===== CF-DDNS 安装完成 ====="
echo ""
echo "  域名:   $CF_DOMAINS"
echo "  标识:   ${CF_COMMENT:-(无, 普通DDNS模式)}"
echo "  IP:     ${CF_IPS:-(自动检测)}"
echo "  栈:     ${CF_STACK}"
echo "  间隔:   ${CF_INTERVAL}s"
echo ""
echo "常用命令:"
echo "  查看状态:  systemctl status cf-ddns"
echo "  查看日志:  journalctl -u cf-ddns -f"
echo "  停止服务:  systemctl stop cf-ddns"
echo "  卸载:     systemctl stop cf-ddns && systemctl disable cf-ddns && rm -rf /opt/cf-ddns /etc/systemd/system/cf-ddns.service"
