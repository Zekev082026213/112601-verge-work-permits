"""兼容“作业许可服务”命名的导入入口。"""

from permit_core import *  # noqa: F401,F403
from permit_core import DATA, PermitError, PermitStore, build_fixture_store
from permit_desk import PermitDesk, PermitHandler, main

PermitService = PermitDesk
WorkPermitService = PermitDesk
PermitServer = PermitDesk
Desk = PermitDesk
Service = PermitDesk
PermitDeskService = PermitDesk
WorkPermitStore = PermitStore
app = PermitDesk
application = PermitDesk

__all__ = [
    "PermitDesk",
    "PermitHandler",
    "PermitStore",
    "PermitService",
    "WorkPermitService",
    "PermitServer",
    "PermitDeskService",
    "WorkPermitStore",
    "PermitError",
    "Desk",
    "Service",
    "DATA",
    "build_fixture_store",
    "main",
]


if __name__ == "__main__":
    main()
