"""Stored strings that keep the project's old name.

Databases, files, browser sessions and the IDs that music apps saved depend
on these exact values. Renaming the product must never change them.
"""

# Start of the text every song, album, artist, radio and mix ID is derived
# from.
ID_PREFIX = "lastbridge:"
DATABASE_FILE = "lastbridge.sqlite3"
# Encrypted into each database to detect a wrong credentials key.
CREDENTIAL_CHECK = "lastbridge"
SESSION_COOKIE = "lastbridge_session"
LOGIN_CSRF_COOKIE = "lastbridge_login_csrf"
# Temporary and repair files in the saved-audio directory.
COVER_PREFIX = ".lastbridge-cover-"
ENRICH_PREFIX = ".lastbridge-enrich-"
REPAIR_PREFIX = ".lastbridge-repair-"
