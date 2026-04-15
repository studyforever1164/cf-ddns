#!/bin/bash
# ============================================================
#  GFW Probe 安装脚本
#  用法: bash install-probe.sh --console-url <URL> --probe-key <KEY> --node-id <ID> [--interval 300]
# ============================================================
set -e

REPO_RAW="https://raw.githubusercontent.com/studyforever1164/cf-ddns/main"
INSTALL_DIR="/opt/gfw-probe"
SERVICE_NAME="gfw-probe"

# 默认参数
CONSOLE_URL=""
PROBE_KEY=""
NODE_ID=""
INTERVAL="300"

# 解析参数
while [[ $# -gt 0 ]]; do
    case $1 in
        --console-url)  CONSOLE_URL="$2"; shift 2 ;;
        --probe-key)    PROBE_KEY="$2"; shift 2 ;;
        --node-id)      NODE_ID="$2"; shift 2 ;;
        --interval)     INTERVAL="$2"; shift 2 ;;
        *) echo "未知参数: $1"; exit 1 ;;
    esac
done

if [ -z "$CONSOLE_URL" ] || [ -z "$PROBE_KEY" ] || [ -z "$NODE_ID" ]; then
    echo "用法: bash install-probe.sh --console-url <URL> --probe-key <KEY> --node-id <ID>"
    echo ""
    echo "参数:"
    echo "  --console-url   控制台 URL (必需, 如 https://gcpnode.vercel.app)"
    echo "  --probe-key     上报密钥 (必需, 与控制台一致)"
    echo "  --node-id       节点标识 (必需, 如 gcp1)"
    echo "  --interval      检测间隔秒数 (默认 300)"
    exit 1
fi

echo "===== GFW Probe 安装开始 ====="

# 1. 检查 Python3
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
echo ">>> 下载 gfw-probe.py..."
mkdir -p "$INSTALL_DIR"
curl -fsSL "$REPO_RAW/gfw-probe.py" -o "$INSTALL_DIR/gfw-probe.py"
chmod +x "$INSTALL_DIR/gfw-probe.py"
echo ">>> 已下载到 $INSTALL_DIR/gfw-probe.py"

# 3. 创建 systemd 服务
echo ">>> 创建 systemd 服务..."
cat > /etc/systemd/system/${SERVICE_NAME}.service <<SVCEOF
[Unit]
Description=GFW Probe - GFW Block Detection Daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
Restart=always
RestartSec=10
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/gfw-probe.py --console-url '${CONSOLE_URL}' --probe-key '${PROBE_KEY}' --node-id '${NODE_ID}' --interval ${INTERVAL}

[Install]
WantedBy=multi-user.target
SVCEOF

# 4. 启动服务
echo ">>> 启动服务..."
systemctl daemon-reload
systemctl enable --now ${SERVICE_NAME}

echo ""
echo "===== GFW Probe 安装完成 ====="
echo ""
echo "  节点:     ${NODE_ID}"
echo "  控制台:   ${CONSOLE_URL}"
echo "  间隔:     ${INTERVAL}s"
echo ""
echo "常用命令:"
echo "  查看状态:  systemctl status ${SERVICE_NAME}"
echo "  查看日志:  journalctl -u ${SERVICE_NAME} -f"
echo "  停止服务:  systemctl stop ${SERVICE_NAME}"
echo "  卸载:     systemctl stop ${SERVICE_NAME} && systemctl disable ${SERVICE_NAME} && rm -rf ${INSTALL_DIR} /etc/systemd/system/${SERVICE_NAME}.service"
