"""Entry point for python -m k8s_dr_mcp."""

from k8s_dr_mcp.server import create_server


def main() -> None:
    mcp = create_server()
    mcp.run()


if __name__ == "__main__":
    main()
