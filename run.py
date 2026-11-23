"""polygate 启动入口。

用法：
    python run.py

可通过环境变量自定义：
    POLYGATE_CONFIG  配置文件路径（默认 config.example.yaml）
    POLYGATE_HOST    监听地址（默认 127.0.0.1）
    POLYGATE_PORT    监听端口（默认 8000）

    python run.py --demo   # 无需真实 Key 的十分钟体验模式
"""

import argparse
import os

import uvicorn

from polygate.server import create_app

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="polygate OpenAI-compatible gateway")
    parser.add_argument("--demo", action="store_true", help="启动隔离的本地体验环境")
    parser.add_argument("--host", default=os.environ.get("POLYGATE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("POLYGATE_PORT", "8000")))
    parser.add_argument(
        "--forwarded-allow-ips",
        default=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        help="reverse-proxy IPs trusted for X-Forwarded-* headers",
    )
    args = parser.parse_args()
    app = create_app(demo=True if args.demo else None)
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        reload=False,
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips=args.forwarded_allow_ips,
        server_header=False,
    )
