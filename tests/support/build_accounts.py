"""Account setup uses the same storage composition as the application CLI."""

from pathlib import Path

from lbbridge.bootstrap import account_storage
from lbbridge.config import Settings
from lbbridge.features.accounts.application.service import Accounts


def make_accounts(directory: Path) -> Accounts:
    return account_storage(Settings(_env_file=None, data_dir=directory))[2]
