import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from tempfile import TemporaryFile

import httpx
from starlette.concurrency import run_in_threadpool

from lastbridge.config import Settings
from lastbridge.features.accounts.adapters.sqlite.repository import (
    AccountRepository,
)
from lastbridge.features.accounts.application.service import Accounts
from lastbridge.features.accounts.application.tokens import ListenTokens
from lastbridge.features.administration.adapters.filesystem.usage import (
    StorageUsage,
)
from lastbridge.features.administration.adapters.sqlite.repository import (
    AudioSettingsRepository,
    DashboardRepository,
)
from lastbridge.features.administration.application.service import (
    Administration,
)
from lastbridge.features.catalog.adapters.http.artwork import ArtworkLookup
from lastbridge.features.catalog.adapters.sqlite.extras import (
    ArtistExtrasRepository,
)
from lastbridge.features.catalog.adapters.sqlite.repository import (
    CatalogRepository,
)
from lastbridge.features.catalog.adapters.subsonic.documents import (
    client_document,
)
from lastbridge.features.catalog.adapters.youtube.documents import (
    MetadataDocuments,
)
from lastbridge.features.catalog.adapters.youtube.provider import (
    MetadataProvider,
)
from lastbridge.features.catalog.application.ports import MetadataPort
from lastbridge.features.catalog.application.service import Catalog
from lastbridge.features.discovery.adapters.sqlite.repository import (
    MixRepository,
)
from lastbridge.features.discovery.application.service import Mixes
from lastbridge.features.library.adapters.sqlite.repository import (
    LibraryRepository,
)
from lastbridge.features.library.application.corrections import (
    RecordingCorrections,
)
from lastbridge.features.library.application.service import Library
from lastbridge.features.listen_sync.adapters.sqlite.loves import (
    LoveIntentWriter,
)
from lastbridge.features.listen_sync.adapters.sqlite.repository import (
    SyncRepository,
)
from lastbridge.features.listen_sync.application.service import ListenSync
from lastbridge.features.lyrics.adapters.lrclib.provider import Lrclib
from lastbridge.features.lyrics.adapters.sqlite.repository import (
    LyricsRepository,
)
from lastbridge.features.lyrics.application.service import Lyrics
from lastbridge.features.playback.adapters.catalog import CatalogArtwork
from lastbridge.features.playback.adapters.filesystem.artwork import (
    AlbumCovers,
)
from lastbridge.features.playback.adapters.filesystem.enrichment import (
    EnrichmentFiles,
)
from lastbridge.features.playback.adapters.filesystem.metadata import (
    MetadataWriter,
)
from lastbridge.features.playback.adapters.filesystem.storage import AudioFiles
from lastbridge.features.playback.adapters.http.response import AudioResponse
from lastbridge.features.playback.adapters.jellyfin.notifier import (
    JellyfinScanNotifier,
)
from lastbridge.features.playback.adapters.jumo.provider import (
    AudioProvider as JumoAudioProvider,
)
from lastbridge.features.playback.adapters.provider import (
    AudioProvider as AudioProviderRouter,
)
from lastbridge.features.playback.adapters.rhythmax.provider import (
    AudioProvider as RhythmaxAudioProvider,
)
from lastbridge.features.playback.adapters.sqlite.enrichment import (
    EnrichmentRepository,
)
from lastbridge.features.playback.adapters.sqlite.queue import QueueRepository
from lastbridge.features.playback.adapters.sqlite.repository import (
    MediaFileRepository,
)
from lastbridge.features.playback.adapters.youtube.provider import (
    AudioProvider,
)
from lastbridge.features.playback.application.artwork import SavedArtwork
from lastbridge.features.playback.application.enrichment import SavedEnrichment
from lastbridge.features.playback.application.media import MediaPlacement
from lastbridge.features.playback.application.ports import (
    AudioProvider as AudioProviderPort,
)
from lastbridge.features.playback.application.queue import PlayQueue
from lastbridge.features.playback.application.service import AudioCache
from lastbridge.features.playback.domain.models import MediaDescriptor
from lastbridge.features.playlists.adapters.lastfm.imports import (
    LastfmPlaylistProvider,
)
from lastbridge.features.playlists.adapters.sqlite.imports import (
    ImportRepository,
)
from lastbridge.features.playlists.adapters.sqlite.repository import (
    PlaylistRepository,
)
from lastbridge.features.playlists.adapters.youtube.imports import (
    PlaylistProvider,
)
from lastbridge.features.playlists.adapters.youtube.matching import (
    PlaylistResolver,
)
from lastbridge.features.playlists.application.imports import Imports
from lastbridge.features.playlists.application.service import Playlists
from lastbridge.features.radio.adapters.catalog import RadioCatalog
from lastbridge.features.radio.adapters.sqlite.repository import (
    RadioRepository,
)
from lastbridge.features.radio.adapters.sqlite.stations import (
    StationRepository,
)
from lastbridge.features.radio.application.service import Radio
from lastbridge.features.radio.application.stations import Stations
from lastbridge.platform.credentials import Credentials
from lastbridge.platform.database import Database
from lastbridge.platform.migrations import migrate
from lastbridge.providers.lastfm.client import Lastfm
from lastbridge.providers.lastfm.session import LastfmSession
from lastbridge.providers.listenbrainz.client import ListenBrainz
from lastbridge.providers.listenbrainz.limiter import Limiter
from lastbridge.providers.metabrainz.oauth import MetaBrainz


@dataclass(frozen=True)
class Providers:
    metadata: MetadataPort | None = None
    audio: AudioProviderPort | None = None
    metabrainz: MetaBrainz | None = None
    # Serves background work; ListenBrainz shares one limiter per process.
    listenbrainz: ListenBrainz | None = None


@dataclass(frozen=True)
class Services:
    database: Database
    credentials: Credentials
    accounts: Accounts
    catalog: Catalog
    library: Library
    corrections: RecordingCorrections
    enrichment: SavedEnrichment | None
    audio: AudioCache
    play_queue: PlayQueue
    http_client: httpx.AsyncClient
    lastfm: Lastfm
    metabrainz: MetaBrainz
    listen_auth: ListenTokens
    lyrics: Lyrics
    sync: ListenSync
    mixes: Mixes
    radio: Radio
    stations: Stations
    playlists: Playlists
    password_limit: asyncio.Semaphore
    administration: Administration


def account_storage(
    config: Settings,
) -> tuple[Database, Credentials, Accounts]:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    credentials = Credentials(
        config.data_dir, config.data_dir / "lastbridge.sqlite3"
    )
    database = Database(config.data_dir)
    migrate(database, credentials)
    return (
        database,
        credentials,
        Accounts(AccountRepository(database), credentials),
    )


def catalog_media_descriptor(catalog, source, policy):
    stored = catalog.read_source(source, "song")
    document = stored["document"]
    return MediaDescriptor(
        source=source,
        policy=policy,
        title=document.get("title") or source,
        artist=document.get("artist") or "Unknown Artist",
        album=document.get("album"),
        album_artist=document.get("artist"),
        track_number=document.get("track"),
        year=document.get("year"),
    )


@asynccontextmanager
async def bootstrap(
    config: Settings,
    *,
    start_workers: bool = True,
    providers: Providers | None = None,
) -> AsyncIterator[Services]:
    selected = providers if providers is not None else Providers()
    try:
        for directory in (
            config.data_dir,
            config.data_dir / "cache",
            config.data_dir / "saved",
        ):
            directory.mkdir(parents=True, exist_ok=True)
            with TemporaryFile(dir=directory):
                pass
    except OSError:
        raise RuntimeError(
            "Cannot initialize writable Lastbridge storage"
        ) from None

    async with AsyncExitStack() as resources:
        try:
            database, credentials, accounts = await run_in_threadpool(
                account_storage, config
            )
            audio_settings_repository = AudioSettingsRepository(database)
            audio_settings = (
                audio_settings_repository.snapshot().within_ceilings(
                    (
                        config.audio_cache_bytes,
                        config.audio_file_max_bytes,
                        config.audio_free_reserve_bytes,
                    )
                )
            )
            lastfm = Lastfm(
                config.lastfm_api_key.get_secret_value(),
                config.lastfm_api_secret.get_secret_value(),
            )
        except Exception:
            raise RuntimeError(
                "Cannot initialize account storage/credentials"
            ) from None

        client = await resources.enter_async_context(
            httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=5.0),
                limits=httpx.Limits(
                    max_connections=20, max_keepalive_connections=10
                ),
                follow_redirects=False,
            )
        )
        metabrainz = (
            selected.metabrainz
            if selected.metabrainz is not None
            else MetaBrainz(
                client,
                config.metabrainz_client_id,
                config.metabrainz_client_secret.get_secret_value(),
            )
        )
        listen_auth = ListenTokens(
            accounts.repository, credentials, metabrainz
        )
        listenbrainz = (
            selected.listenbrainz
            if selected.listenbrainz is not None
            else ListenBrainz(client, Limiter(), "background")
        )
        try:
            repository = CatalogRepository(database, client_document)
            catalog = Catalog(
                repository,
                selected.metadata
                if selected.metadata is not None
                else MetadataProvider(),
                MetadataDocuments(repository),
                ArtworkLookup(repository),
                ArtistExtrasRepository(database),
            )
            library = Library(
                LibraryRepository(
                    database, audio_settings.policy, LoveIntentWriter()
                ),
                catalog,
                audio_settings.policy,
            )
            media_files = None
            media_placement = None
            metadata_writer = None
            descriptor_factory = None
            ready_notifier = None
            saved_artwork = None
            if providers is None:
                media_files = MediaFileRepository(database)
                media_placement = MediaPlacement(media_files)
                metadata_writer = MetadataWriter()

                def make_descriptor(source, policy):
                    return catalog_media_descriptor(catalog, source, policy)

                descriptor_factory = make_descriptor
                if config.jellyfin_scan_url:
                    ready_notifier = JellyfinScanNotifier(
                        config.jellyfin_scan_url,
                        config.jellyfin_api_key.get_secret_value(),
                    )
            storage = AudioFiles(
                config.data_dir / "cache" / "audio",
                budget=audio_settings.cache_bytes,
                maximum=audio_settings.file_max_bytes,
                reserve=audio_settings.free_reserve_bytes,
                policy=audio_settings.policy,
                saved_directory=config.data_dir / "saved" / "audio",
                pins=library.pins(),
                media_files=media_files,
                media_placement=media_placement,
                metadata_writer=metadata_writer,
                descriptor_factory=descriptor_factory,
                enrichment_store=EnrichmentRepository(database),
            )
            if selected.audio is None:

                def recording_lookup(source):
                    return catalog.read_source(source, "song")["document"]

                provider = AudioProviderRouter(
                    AudioProvider(timeout=audio_settings.timeout_seconds),
                    JumoAudioProvider(
                        recording_lookup,
                        timeout=audio_settings.timeout_seconds,
                        settings=audio_settings,
                    ),
                    audio_settings,
                    rhythmax=RhythmaxAudioProvider(
                        recording_lookup,
                        timeout=audio_settings.timeout_seconds,
                    ),
                )
            else:
                provider = selected.audio
            if media_files is not None:
                saved_artwork = SavedArtwork(
                    media_files,
                    CatalogArtwork(catalog, client),
                    AlbumCovers(config.data_dir / "saved" / "audio"),
                    ready_notifier,
                )
                ready_notifier = saved_artwork
            audio = AudioCache(
                storage,
                provider,
                AudioResponse,
                ready_notifier,
            )
        except Exception:
            raise RuntimeError("Cannot initialize audio cache") from None
        resources.push_async_callback(audio.close)
        corrections = RecordingCorrections(
            library.repository,
            catalog,
            library,
            PlaylistResolver(catalog.provider.fetch, catalog.song),
        )
        play_queue = PlayQueue(
            QueueRepository(database), catalog, audio, library
        )
        resources.push_async_callback(play_queue.close)
        resources.push_async_callback(library.close)
        await library.start(audio, worker=start_workers)

        dashboard = DashboardRepository(database, audio_settings.policy)

        async def configure_audio(settings):
            await audio.configure(settings)
            library.policy = settings.policy
            library.repository.policy = settings.policy
            dashboard.policy = settings.policy
            await library.reconcile()

        radio = Radio(
            RadioRepository(database),
            RadioCatalog(catalog),
            library,
            LastfmSession(lastfm, client),
        )
        stations = Stations(StationRepository(database))
        resources.push_async_callback(radio.close)
        lyrics = Lyrics(LyricsRepository(database), catalog, Lrclib(client))
        resources.push_async_callback(lyrics.close)
        enrichment = None
        if media_files is not None:
            enrichment = SavedEnrichment(
                EnrichmentRepository(database),
                media_files,
                EnrichmentFiles(audio, saved_artwork.covers, metadata_writer),
                catalog,
                lyrics,
                descriptor_factory,
                saved_artwork.source,
                saved_artwork.covers,
            )
            saved_artwork.enrichment = enrichment
            if start_workers:
                saved_artwork.start()
        sync = ListenSync(
            SyncRepository(database),
            catalog,
            library,
            listenbrainz,
            listen_auth,
            inactive_ttl=config.mix_inactive_days * 86400,
        )
        resources.push_async_callback(sync.close)
        mixes = Mixes(
            MixRepository(database),
            catalog,
            library,
            listenbrainz,
            listen_auth,
            lookup_interval=config.mix_lookup_seconds,
            refresh_interval=config.mix_refresh_hours * 3600,
            inactive_ttl=config.mix_inactive_days * 86400,
        )
        resources.push_async_callback(mixes.close)
        imports = Imports(
            ImportRepository(database),
            PlaylistProvider(catalog.provider.fetch, catalog.song),
            catalog,
            library,
            LastfmPlaylistProvider(
                client, catalog.provider.fetch, catalog.song
            ),
        )
        resources.push_async_callback(imports.close)
        playlists = Playlists(
            PlaylistRepository(database, library.repository),
            catalog,
            library,
            mixes,
            radio,
            imports,
        )
        if start_workers:
            await sync.start()
            await mixes.start()
            await imports.start()
        yield Services(
            database=database,
            credentials=credentials,
            accounts=accounts,
            catalog=catalog,
            library=library,
            corrections=corrections,
            enrichment=enrichment,
            audio=audio,
            play_queue=play_queue,
            http_client=client,
            lastfm=lastfm,
            metabrainz=metabrainz,
            listen_auth=listen_auth,
            lyrics=lyrics,
            sync=sync,
            mixes=mixes,
            radio=radio,
            stations=stations,
            playlists=playlists,
            password_limit=asyncio.Semaphore(2),
            administration=Administration(
                dashboard,
                StorageUsage(storage),
                downloads=library.retry,
                mixes=mixes.request,
                sync=sync.control,
                charts=imports.retry_shared,
                rename_chart=imports.rename_shared,
                stations=stations,
                import_queue=imports,
                audio_settings=audio_settings_repository,
                configure_audio=configure_audio,
                audio_ceilings=(
                    config.audio_cache_bytes,
                    config.audio_file_max_bytes,
                    config.audio_free_reserve_bytes,
                ),
            ),
        )
