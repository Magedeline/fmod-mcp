#!/usr/bin/env python3
"""Helper to publish fmod-mcp to PyPI using an environment variable."""

import os
import subprocess
import sys


def main():
    token = os.environ.get("PYPI_API_TOKEN")
    if not token:
        print("Error: Set the PYPI_API_TOKEN environment variable.")
        print("Example: $env:PYPI_API_TOKEN='pypi-...'  (PowerShell)")
        print("Example: export PYPI_API_TOKEN=pypi-...   (Bash)")
        sys.exit(1)

    print("Building package...")
    subprocess.run([sys.executable, "-m", "build"], check=True)

    print("Uploading to PyPI...")
    subprocess.run(
        [
            sys.executable,
            "-m",
            "twine",
            "upload",
            "dist/*",
        ],
        env={**os.environ, "TWINE_USERNAME": "__token__", "TWINE_PASSWORD": token},
        check=True,
    )
    print("Done!")


if __name__ == "__main__":
    main()
