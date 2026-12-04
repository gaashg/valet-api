# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Run PostgreSQL from portable binaries: no installer, no admin rights, no service.

The binaries live outside the repo, in ``valet/.tools/pgsql`` by default (override with
``PG_BIN_DIR``). Tests start a throwaway server per run. For local development:

    uv run python -m devtools.portable_pg start    # persistent dev DB on port 54329
    uv run python -m devtools.portable_pg stop
    uv run python -m devtools.portable_pg url

The server listens on 127.0.0.1 only and trusts local connections, so it is for
development and tests only.
"""

import os
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

VALET_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIN_DIR = VALET_ROOT / ".tools" / "pgsql" / "bin"
DEV_DATA_DIR = VALET_ROOT / ".tools" / "pgdata"
DEV_PORT = 54329
DEV_DATABASE = "parking_dev"


def _exe(name: str) -> str:
    return name + (".exe" if os.name == "nt" else "")


def find_bin_dir() -> Path | None:
    configured = os.environ.get("PG_BIN_DIR")
    bin_dir = Path(configured) if configured else DEFAULT_BIN_DIR
    return bin_dir if (bin_dir / _exe("pg_ctl")).is_file() else None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class PortableServer:
    bin_dir: Path
    data_dir: Path
    port: int
    fast_and_unsafe: bool = False  # fsync off: fine for throwaway test data only

    def url(self, database: str = "postgres") -> str:
        return f"postgresql+psycopg://postgres@127.0.0.1:{self.port}/{database}"

    def _run(self, *args: str) -> None:
        subprocess.run(args, check=True, capture_output=True)

    def initialized(self) -> bool:
        return (self.data_dir / "PG_VERSION").is_file()

    def init(self) -> None:
        if self.initialized():
            return
        self._run(
            str(self.bin_dir / _exe("initdb")),
            "-D", str(self.data_dir),
            "-U", "postgres",
            "-A", "trust",
            "-E", "UTF8",
            "--no-locale",
        )  # fmt: skip

    def running(self) -> bool:
        result = subprocess.run(
            [str(self.bin_dir / _exe("pg_ctl")), "-D", str(self.data_dir), "status"],
            capture_output=True,
        )
        return result.returncode == 0

    def start(self) -> None:
        options = f"-p {self.port} -c listen_addresses=127.0.0.1"
        if self.fast_and_unsafe:
            options += " -c fsync=off -c synchronous_commit=off -c full_page_writes=off"
        # Not _run(): the server inherits pg_ctl's stdout/stderr, so capturing them would
        # wait for the server to exit. Everything goes to server.log instead.
        # On Windows the server also needs a console of its own: if it shares the caller's
        # console and that console closes, new backends fail with 0xC0000142.
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.run(
            [
                str(self.bin_dir / _exe("pg_ctl")),
                "-D", str(self.data_dir),
                "-o", options,
                "-l", str(self.data_dir / "server.log"),
                "-w",
                "start",
            ],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )  # fmt: skip

    def stop(self) -> None:
        self._run(
            str(self.bin_dir / _exe("pg_ctl")), "-D", str(self.data_dir), "-m", "fast", "-w", "stop"
        )

    def create_database(self, name: str) -> None:
        """Create the database unless it exists."""
        result = subprocess.run(
            [
                str(self.bin_dir / _exe("createdb")),
                "-h", "127.0.0.1", "-p", str(self.port), "-U", "postgres", name,
            ],
            capture_output=True,
            text=True,
        )  # fmt: skip
        if result.returncode != 0 and "already exists" not in result.stderr:
            raise RuntimeError(f"createdb failed: {result.stderr.strip()}")


def _dev_server() -> PortableServer:
    bin_dir = find_bin_dir()
    if bin_dir is None:
        sys.exit(f"PostgreSQL binaries not found in {DEFAULT_BIN_DIR} (or PG_BIN_DIR)")
    return PortableServer(bin_dir, DEV_DATA_DIR, DEV_PORT)


def main(argv: list[str]) -> None:
    command = argv[0] if argv else "status"
    server = _dev_server()
    if command == "start":
        server.init()
        if not server.running():
            server.start()
        server.create_database(DEV_DATABASE)
        print(f"running: {server.url(DEV_DATABASE)}")
    elif command == "stop":
        if server.running():
            server.stop()
        print("stopped")
    elif command == "url":
        print(server.url(DEV_DATABASE))
    elif command == "status":
        print("running" if server.initialized() and server.running() else "not running")
    else:
        sys.exit("usage: python -m devtools.portable_pg [start|stop|status|url]")


if __name__ == "__main__":
    main(sys.argv[1:])
