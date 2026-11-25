"""Conventional main entrypoint; delegates to :mod:`permit_desk`."""

from permit_desk import PermitDesk, app, application, create_server, main

if __name__ == "__main__":
    main()

__all__ = ["PermitDesk", "app", "application", "create_server", "main"]
