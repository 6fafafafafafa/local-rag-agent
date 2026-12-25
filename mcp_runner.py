# -*- coding: utf-8 -*-
"""打包后的 MCP 服务启动器（控制台程序）：mcp_runner.exe --mcp demo|weather"""
import sys


def main():
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "--mcp":
        name = args[1]
        if name == "demo":
            import mcp_demo_server
            mcp_demo_server.main()
            return
        if name == "weather":
            import mcp_weather_server
            mcp_weather_server.main()
            return
    sys.exit(2)


if __name__ == "__main__":
    main()
