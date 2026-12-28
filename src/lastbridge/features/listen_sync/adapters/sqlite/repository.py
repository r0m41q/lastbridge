from lastbridge.features.listen_sync.adapters.sqlite.checks import (
    CheckRepository,
)
from lastbridge.features.listen_sync.adapters.sqlite.delivery import (
    DeliveryRepository,
)
from lastbridge.features.listen_sync.adapters.sqlite.imports import (
    ImportRepository,
)
from lastbridge.features.listen_sync.adapters.sqlite.loves import (
    LoveRepository,
)
from lastbridge.features.listen_sync.adapters.sqlite.reports import (
    ReportRepository,
)


class SyncRepository(
    ReportRepository,
    DeliveryRepository,
    ImportRepository,
    LoveRepository,
    CheckRepository,
):
    def __init__(self, database):
        self.database = database
