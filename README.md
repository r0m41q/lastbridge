# lbbridge

A self-hosted OpenSubsonic server that combines ListenBrainz recommendations and YouTube Music into your Subsonic client. Listen in your music app; manage accounts, imports, and server settings in the web UI.

- Search and play artists, albums, and songs.
- Personal mixes based on user's ListenBrainz listening.
- Sync song likes and scrobbles with ListenBrainz.
- Import public YouTube playlists, with daily refreshes for shared charts.
- Keep favorites and playlists downloaded for use with Jellyfin.
- Synced lyrics.
- Internet radio.

Each user has their own library and ListenBrainz account.

## Get started

Copy the example configuration:

```sh
cp .env.example .env
```

Edit `.env`:

- Set `LBBRIDGE_PUBLIC_URL` to the URL you will use to open lbbridge.
- Register an application at [MetaBrainz](https://metabrainz.org/profile/applications) with the callback URL `<LBBRIDGE_PUBLIC_URL>/listenbrainz/callback`. Add its client ID and secret as `LBBRIDGE_METABRAINZ_CLIENT_ID` and `LBBRIDGE_METABRAINZ_CLIENT_SECRET`.
- For access from other devices, set `LBBRIDGE_HOST=0.0.0.0`.

On Linux, create the storage folders first and give them to the container's user:

```sh
mkdir -p data/saved/audio
sudo chown -R 10001:10001 data
```

Start the server and create your administrator account:

```sh
docker compose up -d --build
docker compose exec lbbridge /app/venv/bin/python -m lbbridge.manage bootstrap-admin admin
```

Open your configured URL, sign in, and link ListenBrainz. Music apps work only for linked accounts. Generate a **client password** on the account page, then connect your music app with the server URL, your username, and that password. Your browser password is separate.

Enable server scrobbling in your music app to send listens to ListenBrainz.
Administrators can add other users from **Administration**.

## Using lbbridge

Like a song to save it and sync the like to ListenBrainz. Choose **Keep downloaded** on a playlist to save its audio on the server too. Normal playlists don't retain audio. Use **Choose recording** in Saved library to replace a wrong or unavailable track.

Use **Playlists** in the web UI to import a public YouTube playlist by URL or ID. Imports stay private and update when you choose **Refresh now**. Review unmatched tracks before adding it. Administrators can share YouTube charts with everyone and set each chart's interval under **Administration → Shared YouTube charts → Refresh every (days)**. Manage import jobs and internet radio stations from **Administration**.

Personal mixes fill gradually: the server looks up one song every 2 minutes for all users, so a new user's mixes can take most of a day to fill. Set `LBBRIDGE_MIX_LOOKUP_SECONDS` (10 to 3600) to change the pace.

Audio providers, format, and cache limits are also in **Administration**. The first play of an uncached song may take a few seconds to start.

## Storage and Jellyfin

Storage defaults to `./data`. To use separate disks, set `LBBRIDGE_DATA_DIR_HOST` for the database and cache, and `LBBRIDGE_SAVED_AUDIO_DIR_HOST` for saved music. Both directories must be writable by the container's user, UID `10001`, and the data directory needs a `saved/audio` folder inside. Create them before the first start.

Point Jellyfin at the saved music directory; lbbridge writes audio tags, album covers, and lyrics there. Use **Saved file** in Saved library to repair tags and fill missing artwork or lyrics without downloading again. Optional scan notifications are configured in [.env.example](.env.example).

Before upgrading, stop lbbridge and back up the data and saved music directories together, including `credentials.key`.

## Update

After pulling the latest changes:

```sh
docker compose up -d --build --force-recreate
```

### Upgrading from a version that used Last.fm

Connect Last.fm in your [ListenBrainz](https://listenbrainz.org) settings first, to bring your listening history over. Back up as described above: the upgrade cannot be undone without it.

The app is now called lbbridge. In `.env`, rename every `LASTBRIDGE_` setting to `LBBRIDGE_`, delete the two `LASTBRIDGE_LASTFM_` settings, and add the MetaBrainz settings from [Get started](#get-started). Then update with `--remove-orphans`, which removes the container left under the old service name:

```sh
docker compose up -d --build --force-recreate --remove-orphans
```

Every user must then link ListenBrainz on the account page before their music app works again. Saved songs, your own playlists and play history are kept. Last.fm playlist imports and the old mixes are removed.
