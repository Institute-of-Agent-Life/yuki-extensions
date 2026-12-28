"""Local personal commands and ACP stdio. No model or independent identity service."""

import argparse
from yuki.client_sdk.cli import add_client_parser, run_client_command


def main():
    parser = argparse.ArgumentParser(prog="yuki")
    commands = parser.add_subparsers(dest="command", required=True)
    add_client_parser(commands)
    from yuki.acp_adapter import add_acp_parser, run_acp_command
    add_acp_parser(commands)
    args = parser.parse_args()
    return run_client_command(args) if args.command == "client" else run_acp_command(args)


if __name__ == "__main__":
    raise SystemExit(main())
