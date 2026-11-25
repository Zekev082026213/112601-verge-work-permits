"""Server-named compatibility entrypoint."""

from permit_desk import PermitDesk, PermitService, app, create_server, main

server = PermitDesk

if __name__ == "__main__":
    main()

__all__ = ["PermitDesk", "PermitService", "app", "create_server", "main", "server"]
