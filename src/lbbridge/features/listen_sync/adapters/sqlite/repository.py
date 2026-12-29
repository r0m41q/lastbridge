from lbbridge.features.listen_sync.adapters.sqlite.checks import (
    CheckRepository,
)
from lbbridge.features.listen_sync.adapters.sqlite.delivery import (
    DeliveryRepository,
)
from lbbridge.features.listen_sync.adapters.sqlite.imports import (
    ImportRepository,
)
from lbbridge.features.listen_sync.adapters.sqlite.loves import (
    LoveRepository,
)
from lbbridge.features.listen_sync.adapters.sqlite.reports import (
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
