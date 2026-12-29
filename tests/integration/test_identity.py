"""The rename to lbbridge must not change anything stored data depends on.

Every value here was written by releases made under the old name. A failure
means existing databases, files, sessions or the IDs that music apps saved
would stop working.
"""

from support.accounts import login
from support.build_accounts import make_accounts
from support.build_mixes import make_mixes

from lbbridge.features.catalog.domain import documents
from lbbridge.features.radio.application.service import Radio
from lbbridge.shared import identity


def test_persisted_strings_are_unchanged():
    values = {
        name: value for name, value in vars(identity).items() if name.isupper()
    }
    assert values == {
        "ID_PREFIX": "lastbridge:",
        "DATABASE_FILE": "lastbridge.sqlite3",
        "CREDENTIAL_CHECK": "lastbridge",
        "SESSION_COOKIE": "lastbridge_session",
        "LOGIN_CSRF_COOKIE": "lastbridge_login_csrf",
        "COVER_PREFIX": ".lastbridge-cover-",
        "ENRICH_PREFIX": ".lastbridge-enrich-",
        "REPAIR_PREFIX": ".lastbridge-repair-",
    }


def test_ids_that_music_apps_saved_are_unchanged(tmp_path):
    assert documents.identity("song", "synthetic-source") == (
        "s803dd6a68a35531da43e667d3fabd82a"
    )
    assert documents.identity("album", "synthetic-source") == (
        "a48662982368351048cdb1a99e28231ff"
    )
    assert documents.identity("artist", "synthetic-source") == (
        "afd6b0d7f2ba15744b5c61314a7e7a64b"
    )
    assert Radio.playlist_id(1) == "pd3fb6926f6c555508cf6c7e8326a8e84"
    mixes = make_mixes(make_accounts(tmp_path), None, None, None, None)
    listed = mixes.playlists(
        {"id": 1, "username": "admin", "listenbrainz_name": None}
    )
    assert listed[-1]["name"] == "Loved Tracks"
    assert listed[-1]["id"] == "pbe87726ebd71506aa195aad694636004"


def test_a_data_directory_keeps_its_database_name_and_check(tmp_path):
    database = make_accounts(tmp_path).repository.database
    assert database.path == tmp_path / "lastbridge.sqlite3"
    with database.transaction() as connection:
        sealed = connection.execute(
            "SELECT value FROM credential_check"
        ).fetchone()[0]
    accounts = make_accounts(tmp_path)
    assert accounts.decrypt(sealed) == "lastbridge"


def test_a_browser_sign_in_keeps_the_cookie_names(service):
    client = service[0]
    client.get("/login")
    assert "lastbridge_login_csrf" in client.cookies
    assert login(client).status_code == 303
    assert "lastbridge_session" in client.cookies
