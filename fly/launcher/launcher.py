"""Local HyperFly deployment console."""

import argparse
import webbrowser
from .server import create_server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8798)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        with create_server(args.port) as server:
            url = f"http://127.0.0.1:{server.server_port}/"
            print(f"HyperFly Launcher  {url}  ·  Ctrl+C 退出运维台", flush=True)
            if not args.no_browser:
                webbrowser.open(url)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        parser.exit(1, f"无法启动本地运维台 {exc}\n")


if __name__ == "__main__":
    main()
