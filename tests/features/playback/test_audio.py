import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from support.audio import (
    AUDIO,
    OTHER,
    SOURCE,
    THIRD,
    FakeAudio,
    cache_at,
)
from support.catalog import body, get, search

from lastbridge.features.administration.domain.audio import AudioSettings
from lastbridge.features.playback.adapters.provider import (
    AudioProvider as AudioProviderRouter,
)
from lastbridge.features.playback.adapters.youtube.provider import (
    AudioProvider,
)
from lastbridge.features.playback.adapters.youtube.worker import (
    choose_format,
    download,
)
from lastbridge.shared.errors import CatalogError, ProviderError


def test_authenticated_stream_download_ranges_and_head(catalog_service):
    client, app, _, keys = catalog_service
    fake = app.state.services.audio.provider = FakeAudio()
    song = search(catalog_service)["song"][0]
    params = {
        "apiKey": keys["admin"],
        "v": "1.16.1",
        "c": "test",
        "id": song["id"],
    }
    response = client.get("/rest/stream.view", params=params)
    assert response.status_code == 200
    assert response.content == AUDIO
    assert response.headers["content-type"] == "audio/mp4"
    assert response.headers["content-length"] == str(len(AUDIO))
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-disposition"].startswith("inline;")
    etag = response.headers["etag"]
    for header, expected in (
        ("bytes=100-199", AUDIO[100:200]),
        ("bytes=8100-", AUDIO[8100:]),
        ("bytes=-50", AUDIO[-50:]),
    ):
        response = client.get(
            "/rest/stream", params=params, headers={"Range": header}
        )
        assert response.status_code == 206
        assert response.content == expected
        assert response.headers["content-length"] == str(len(expected))
    response = client.get(
        "/rest/stream", params=params, headers={"Range": "bytes=8192-"}
    )
    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */8192"
    response = client.get(
        "/rest/stream", params=params, headers={"Range": "broken"}
    )
    assert response.status_code == 400
    response = client.get(
        "/rest/stream", params=params, headers={"Range": "bytes=0-9,100-109"}
    )
    assert response.status_code == 206
    assert "multipart/byteranges" in response.headers["content-type"]
    assert (
        AUDIO[:10] in response.content and AUDIO[100:110] in response.content
    )
    response = client.get(
        "/rest/stream",
        params=params,
        headers={"Range": "bytes=0-9", "If-Range": etag},
    )
    assert response.status_code == 206
    response = client.get(
        "/rest/stream",
        params=params,
        headers={"Range": "bytes=0-9", "If-Range": '"old"'},
    )
    assert response.status_code == 200 and response.content == AUDIO
    response = client.head("/rest/stream.view", params=params)
    assert response.status_code == 200 and response.content == b""
    assert response.headers["content-length"] == str(len(AUDIO))
    response = client.post("/rest/download.view", data=params)
    assert response.content == AUDIO
    assert response.headers["content-disposition"].startswith("attachment;")
    # Another linked user's request reuses the same public recording bytes.
    response = client.get(
        "/rest/stream", params=params | {"apiKey": keys["alice"]}
    )
    assert response.content == AUDIO
    assert fake.calls == [SOURCE]
    assert not app.state.services.audio.storage.leases
    assert (
        body(get(catalog_service, "search3", query=""))["searchResult3"][
            "song"
        ]
        == []
    )


def test_multiple_users_stream_different_recordings_concurrently(
    catalog_service,
):
    client, app, _, keys = catalog_service
    active = 0
    maximum_active = 0

    class Delayed(FakeAudio):
        async def fetch(self, *args):
            nonlocal active, maximum_active
            active += 1
            maximum_active = max(maximum_active, active)
            try:
                await asyncio.sleep(0.1)
                return await super().fetch(*args)
            finally:
                active -= 1

    fake = app.state.services.audio.provider = Delayed()
    songs = search(catalog_service)["song"]
    other = app.state.services.catalog.put("song", OTHER, songs[0])
    params = {
        "v": "1.16.1",
        "c": "test",
        "f": "json",
    }
    requests = (
        params | {"apiKey": keys["admin"], "id": songs[0]["id"]},
        params | {"apiKey": keys["alice"], "id": other["id"]},
    )

    async def stream_both():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as async_client:
            return await asyncio.gather(
                *(
                    async_client.get("/rest/stream", params=query)
                    for query in requests
                )
            )

    responses = client.portal.call(stream_both)

    assert [response.status_code for response in responses] == [200, 200]
    assert all(response.content == AUDIO for response in responses)
    assert maximum_active == 2
    assert set(fake.calls) == {SOURCE, OTHER}
    assert not app.state.services.audio.storage.leases


@pytest.mark.parametrize("method", ["stream", "download"])
def test_audio_rejects_auth_unlinked_and_wrong_catalog_ids(
    catalog_service, method
):
    client, app, _, keys = catalog_service
    fake = app.state.services.audio.provider = FakeAudio()
    results = search(catalog_service)
    song = results["song"][0]["id"]
    base = {"v": "1.16.1", "c": "test", "f": "json", "id": song}
    for credentials, code in (
        ({}, 40),
        ({"apiKey": "wrong"}, 44),
        ({"apiKey": keys["unlinked"]}, 50),
    ):
        response = client.get("/rest/" + method, params=base | credentials)
        assert body(response)["error"]["code"] == code
    for item in (
        "../credentials.key",
        results["album"][0]["id"],
        "s" + "0" * 32,
    ):
        assert (
            body(get(catalog_service, method, id=item))["error"]["code"] == 70
        )
    assert fake.calls == []


def test_audio_failure_retry_and_parameters(catalog_service):
    _, app, _, _ = catalog_service
    fake = app.state.services.audio.provider = FakeAudio()
    song = search(catalog_service)["song"][0]["id"]
    fake.fail = True
    assert body(get(catalog_service, "stream", id=song))["error"]["code"] == 0
    assert (
        not app.state.services.audio.entries
        and not app.state.services.audio.storage.leases
    )
    assert list(app.state.services.audio.storage.incoming.iterdir()) == []
    fake.fail = False
    assert (
        body(get(catalog_service, "stream", id=song, timeOffset="10"))[
            "error"
        ]["code"]
        == 0
    )
    assert (
        body(get(catalog_service, "stream", id=song, maxBitRate="-1"))[
            "error"
        ]["code"]
        == 10
    )
    response = get(
        catalog_service, "stream", id=song, format="mp3", maxBitRate="320"
    )
    assert (
        response.content == AUDIO
    )  # Preferred transcode parameters cannot upscale source.
    assert len(fake.calls) == 2


def test_cache_lru_active_leases_restart_and_missing_data(tmp_path):
    async def scenario():
        fake = FakeAudio()
        cache = cache_at(tmp_path, fake)
        first, _ = await cache.acquire(SOURCE)
        second, _ = await cache.acquire(OTHER)
        await cache.release(second)
        third, _ = await cache.acquire(THIRD)
        await cache.release(third)
        # Reduce the three-file budget; the first file is still active.
        cache.storage.budget = 16_384
        cache.storage.trim(0)
        assert first in cache.entries and second not in cache.entries
        await cache.release(first)
        await cache.close()
        incoming = tmp_path / "audio" / ".incoming" / "interrupted"
        incoming.mkdir()
        (incoming / "audio.m4a.part").write_bytes(b"partial")
        orphan = tmp_path / "audio" / f"{OTHER}-aac.m4a"
        orphan.write_bytes(b"uncommitted")
        cache = cache_at(tmp_path, fake)
        assert (
            list(cache.storage.incoming.iterdir()) == []
            and not orphan.exists()
        )
        key, _ = await cache.acquire(SOURCE)
        await cache.release(key)
        assert fake.calls.count(SOURCE) == 1
        (cache.storage.directory / f"{key}.m4a").unlink()
        key, _ = await cache.acquire(SOURCE)
        await cache.release(key)
        assert fake.calls.count(SOURCE) == 2
        await cache.close()

    asyncio.run(scenario())


def test_concurrent_waiters_share_job_and_cancelled_waiter_does_not_cancel_it(
    tmp_path,
):
    async def scenario():
        started, finish = asyncio.Event(), asyncio.Event()

        class Delayed(FakeAudio):
            async def fetch(self, *args):
                started.set()
                await finish.wait()
                return await super().fetch(*args)

        fake = Delayed()
        cache = cache_at(tmp_path, fake)
        first = asyncio.create_task(cache.acquire(SOURCE))
        await started.wait()
        second = asyncio.create_task(cache.acquire(SOURCE))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (
            len(cache.storage.jobs) == 1
            and cache.storage.leases[f"{SOURCE}-aac"] == 1
        )
        finish.set()
        key, _ = await second
        assert fake.calls == [SOURCE]
        await cache.release(key)
        assert not cache.storage.leases and cache.storage.reserved == 0
        await cache.close()

    asyncio.run(scenario())


def test_busy_cache_protects_active_files_and_limits_jobs(tmp_path):
    async def scenario():
        finish = asyncio.Event()

        class Delayed(FakeAudio):
            async def fetch(self, *args):
                await finish.wait()
                return await super().fetch(*args)

        cache = cache_at(tmp_path, Delayed())
        tasks = [
            asyncio.create_task(cache.acquire(s)) for s in (SOURCE, OTHER)
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert cache.storage.reserved == 32_768
        queued = asyncio.create_task(cache.acquire(THIRD))
        await asyncio.sleep(0)
        assert not queued.done()
        assert len(cache.storage.jobs) == 3
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        finish.set()
        entries = await asyncio.gather(*tasks)
        cache.storage.budget = 16_384
        cache.wait_timeout = 0.01
        with pytest.raises(CatalogError, match="queue timed out"):
            await cache.acquire(THIRD)
        assert len(cache.entries) == 2
        for key, _ in entries:
            await cache.release(key)
        await cache.close()

    asyncio.run(scenario())


def test_size_disk_and_shutdown_failures_leave_no_committed_file(
    tmp_path, monkeypatch
):
    async def scenario():
        fake = FakeAudio(b"x" * 8193)
        cache = cache_at(tmp_path, fake)
        with pytest.raises(CatalogError, match="Invalid audio"):
            await cache.acquire(SOURCE)
        assert (
            not cache.entries
            and not cache.storage.jobs
            and not cache.storage.reserved
        )
        assert (
            not cache.storage.leases
            and list(cache.storage.incoming.iterdir()) == []
        )
        monkeypatch.setattr(
            "lastbridge.features.playback.adapters.filesystem.storage"
            ".shutil.disk_usage",
            lambda _: SimpleNamespace(free=0),
        )
        with pytest.raises(CatalogError, match="free space"):
            await cache.acquire(SOURCE)
        assert fake.calls == [SOURCE]
        await cache.close()
        with pytest.raises(CatalogError, match="shutting down"):
            await cache.acquire(SOURCE)

    asyncio.run(scenario())


def test_storage_single_owner_and_malformed_manifest_recovery(tmp_path):
    async def scenario():
        cache = cache_at(tmp_path)
        with pytest.raises(RuntimeError, match="already in use"):
            cache_at(tmp_path)
        await cache.close()
        directory = tmp_path / "audio"
        (directory / f"{SOURCE}-aac.json").write_text(
            '{"policy":"aac","size":42}'
        )
        (directory / f"{SOURCE}-aac.m4a").write_bytes(b"bad")
        cache = cache_at(tmp_path)
        assert not cache.entries
        assert not (directory / f"{SOURCE}-aac.m4a").exists()
        await cache.close()

    asyncio.run(scenario())


def test_response_disconnect_releases_lease(tmp_path):
    async def scenario():
        cache = cache_at(tmp_path)
        response = await cache.response(SOURCE)

        async def send(message):
            if message["type"] == "http.response.body":
                raise OSError("client disconnected")

        async def receive():
            return {"type": "http.disconnect"}

        with pytest.raises(OSError):
            await response(
                {
                    "type": "http",
                    "method": "GET",
                    "headers": [],
                    "asgi": {"spec_version": "2.4"},
                },
                receive,
                send,
            )
        assert not cache.storage.leases
        await cache.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("behavior", ["timeout", "oversized", "unsafe_error"])
def test_audio_worker_is_bounded_and_errors_are_redacted(
    tmp_path, monkeypatch, behavior
):
    async def scenario():
        original = asyncio.create_subprocess_exec
        processes = []
        script = {
            "timeout": "import sys,time; sys.stdin.read(); time.sleep(60)",
            "oversized": "import sys; sys.stdin.read(); print('x'*70000)",
            "unsafe_error": (
                "import sys; sys.stdin.read(); "
                'print(\'{"error":"https://secret.invalid/credential"}\')'
            ),
        }[behavior]

        async def launch(*args, **kwargs):
            process = await original(sys.executable, "-c", script, **kwargs)
            processes.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        with pytest.raises(CatalogError) as error:
            await AudioProvider(
                timeout=0.1 if behavior == "timeout" else 3
            ).fetch(SOURCE, "aac", tmp_path, 8192, 0)
        assert "secret" not in str(error.value)
        assert processes[0].returncode is not None

    asyncio.run(scenario())


def test_source_format_policy_does_not_compare_bitrates_across_codecs():
    aac = {"ext": "m4a", "acodec": "mp4a.40.2", "abr": 129}
    opus = {"ext": "webm", "acodec": "opus", "abr": 145}
    assert choose_format([aac, opus], "aac") == aac
    assert choose_format([aac, opus], "opus") == opus
    with pytest.raises(ProviderError, match="no_audio_format"):
        choose_format([opus], "aac")


def test_audio_cache_applies_administrator_settings(tmp_path):
    async def scenario():
        audio = cache_at(tmp_path)
        audio.provider.timeout = 180
        await audio.configure(
            AudioSettings(
                policy="opus",
                cache_bytes=16 * 1024 * 1024,
                file_max_bytes=4 * 1024 * 1024,
                free_reserve_bytes=2 * 1024 * 1024,
                timeout_seconds=45,
            )
        )
        assert audio.storage.policy == "opus"
        assert audio.storage.budget == 16 * 1024 * 1024
        assert audio.storage.maximum == 4 * 1024 * 1024
        assert audio.storage.reserve == 2 * 1024 * 1024
        assert audio.provider.timeout == 45
        await audio.close()

    asyncio.run(scenario())


def test_audio_provider_router_selects_stream_and_download_roles(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO)

    class Provider:
        def __init__(self, name):
            self.name, self.calls = name, []

        async def configure(self, settings):
            pass

        async def fetch(self, source, policy, directory, maximum, reserve):
            self.calls.append(source)
            (directory / "audio.m4a").write_bytes(AUDIO)
            return {"policy": policy}

    async def scenario():
        youtube = Provider("youtube")
        jumo = Provider("jumo")
        router = AudioProviderRouter(
            youtube,
            jumo,
            AudioSettings(
                stream_provider="jumo",
                download_provider="youtube",
                youtube_fallback=False,
            ),
        )
        await router.fetch_for("stream", SOURCE, "aac", tmp_path, 8192, 0)
        await router.fetch_for("download", OTHER, "aac", tmp_path, 8192, 0)
        assert jumo.calls == [SOURCE]
        assert youtube.calls == [OTHER]

    asyncio.run(scenario())
    assert "Audio provider request started" in caplog.text


def test_audio_provider_failure_is_logged_with_provider_and_role(
    tmp_path, caplog
):
    class Failing:
        async def fetch(self, *args):
            raise CatalogError(0, "Recording unavailable from audio provider")

    async def scenario():
        router = AudioProviderRouter(
            Failing(),
            Failing(),
            AudioSettings(
                stream_provider="youtube",
                download_provider="jumo",
                youtube_fallback=False,
            ),
        )
        with pytest.raises(CatalogError):
            await router.fetch_for(
                "download", SOURCE, "aac", tmp_path, 8192, 0
            )

    asyncio.run(scenario())
    assert "provider=jumo" in caplog.text
    assert "role=download" in caplog.text
    assert "Recording unavailable from audio provider" in caplog.text


def test_worker_full_track_download_and_validation(tmp_path, monkeypatch):
    options = {}

    class Downloader:
        def __init__(self, opts):
            options.update(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            assert download is True and url.endswith(SOURCE)
            selected = list(
                options["format"](
                    {
                        "formats": [
                            {
                                "ext": "m4a",
                                "acodec": "mp4a.40.2",
                                "vcodec": "none",
                                "protocol": "https",
                                "url": "https://example.invalid/audio",
                                "abr": 129,
                            }
                        ]
                    }
                )
            )
            assert selected[0]["ext"] == "m4a"
            Path(options["outtmpl"].replace("%(ext)s", "m4a")).write_bytes(
                AUDIO
            )
            return {"duration": 337}

    monkeypatch.setattr("yt_dlp.YoutubeDL", Downloader)

    def probe(args, **kwargs):
        assert "-t" not in args
        if args[0] == "ffmpeg":
            assert "-xerror" in args
            return SimpleNamespace(returncode=0)
        assert args[0] == "ffprobe"
        return SimpleNamespace(
            stdout=json.dumps(
                {
                    "streams": [{"codec_type": "audio", "codec_name": "aac"}],
                    "format": {"duration": "337.01"},
                }
            )
        )

    monkeypatch.setattr(
        "lastbridge.features.playback.adapters.youtube.worker.subprocess.run",
        probe,
    )
    payload = {
        "source": SOURCE,
        "policy": "aac",
        "directory": str(tmp_path),
        "maximum": 8192,
        "reserve": 0,
    }
    assert download(payload)["policy"] == "aac"
    assert options["continuedl"] is False
    assert options["remote_components"] == []
    assert options["postprocessors"] == []
    with pytest.raises(ProviderError, match="too_large"):
        options["progress_hooks"][0]({"downloaded_bytes": 8193})


def test_shutdown_cancels_acquisition_and_discards_staging(tmp_path):
    async def scenario():
        started = asyncio.Event()

        class Interrupted(FakeAudio):
            async def fetch(self, source, policy, directory, *limits):
                (directory / "audio.m4a.part").write_bytes(b"partial")
                started.set()
                await asyncio.Event().wait()

        cache = cache_at(tmp_path, Interrupted())
        request = asyncio.create_task(cache.acquire(SOURCE))
        await started.wait()
        await cache.close()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not cache.entries and not cache.storage.jobs
        assert cache.storage.reserved == 0 and not cache.storage.leases
        assert list(cache.storage.incoming.iterdir()) == []
        # Lock is released; next startup can recover immediately.
        replacement = cache_at(tmp_path)
        await replacement.close()

    asyncio.run(scenario())


def test_manifest_write_failure_does_not_publish_audio(tmp_path, monkeypatch):
    async def scenario():
        cache = cache_at(tmp_path)

        def fail(*args):
            raise OSError("disk full")

        monkeypatch.setattr(cache.storage, "manifest", fail)
        with pytest.raises(CatalogError, match="acquisition failed"):
            await cache.acquire(SOURCE)
        assert (
            not cache.entries
            and not cache.storage.leases
            and not cache.storage.reserved
        )
        assert list(cache.storage.directory.glob("*.m4a")) == []
        await cache.close()

    asyncio.run(scenario())


def test_opus_policy_and_original_source_bytes(catalog_service):
    client, app, _, keys = catalog_service
    fake = app.state.services.audio.provider = FakeAudio()
    app.state.services.audio.storage.policy = "opus"
    song = search(catalog_service)["song"][0]["id"]
    response = get(catalog_service, "stream", id=song)
    assert response.content == AUDIO
    assert response.headers["content-type"] == "audio/webm"
    assert response.headers["content-disposition"].endswith('.webm"')
    assert fake.calls == [SOURCE]
