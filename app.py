"""Conventional application entrypoint.

Run ``python3 app.py``; set ``PORT`` to override the default port.
"""

from permit_desk import PermitDesk, main

app = PermitDesk
application = PermitDesk

if __name__ == "__main__":
    main()
