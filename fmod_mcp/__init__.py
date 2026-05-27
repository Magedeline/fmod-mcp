"""FMOD Studio MCP Server — AI-assisted FMOD project editing via the Model Context Protocol."""

__version__ = "0.1.0"


def run_server() -> None:
    """Synchronous entry point for the console script."""
    import asyncio
    from .server import main

    asyncio.run(main())
