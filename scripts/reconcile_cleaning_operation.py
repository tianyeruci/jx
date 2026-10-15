"""Compatibility entrypoint for the canonical cleaning-operation CLI."""

from ai_management.operation_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
