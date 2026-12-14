"""Run with python -m renren, never a public listener."""
import argparse
import sys
from pathlib import Path

from . import providers, studio as studio_module
from .errors import Problem
from .dotenv import load_for_startup
from .web import make_server


def main():
    parser = argparse.ArgumentParser(description="人人导演 · 仅供本机访问")
    parser.add_argument("--data", type=Path, default=Path.home() / ".local/share/renren-director",
                        help="作品及运行记录目录")
    parser.add_argument("--port", type=int, default=8765, help="本机端口，默认 8765")
    parser.add_argument("--config", type=Path, help="服务配置文件，未指定时使用离线模拟")
    parser.add_argument("--env-file", type=Path, help="真实模式的私有密钥文件（KEY=value）")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("端口必须在 0 至 65535 之间。")
    try:
        config = providers.load_config(args.config.expanduser() if args.config else None)
        load_for_startup(config,args.config,args.env_file)
        studio = studio_module.Studio(args.data.expanduser(), config)
        try:
            with make_server(studio, config, args.port) as server:
                studio.start()
                mode = "离线模拟" if config["mode"] == "mock" else "真实服务，可能产生费用"
                print(f"人人导演 · {mode}\n在浏览器打开 http://127.0.0.1:{server.server_port}/"
                      "\n按 Ctrl+C 停止服务。", flush=True)
                server.serve_forever()
        finally:
            studio.close()
    except KeyboardInterrupt:
        print("\n已停止。")
    except Problem as exc:
        print(f"启动失败：{exc.message}", file=sys.stderr)
        return 1
    except OSError:
        print("无法启动，请检查端口占用、文件权限和可用空间。", file=sys.stderr)
        return 1
    except Exception:
        print("启动失败，请检查运行环境、配置及数据目录。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
