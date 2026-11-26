import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from support.catalog import body, get
from support.search import GatedSearchProvider, settle, wait_until


def test_gated_provider_bounds_and_records_lookups():
    async def run():
        provider = GatedSearchProvider()

        def lookup(query):
            return asyncio.create_task(
                provider.fetch(
                    {"operation": "search", "query": query, "kinds": ["songs"]}
                )
            )

        first, second, third = lookup("a"), lookup("b"), lookup("c")
        assert await settle(lambda: provider.started == ["a", "b"])
        await asyncio.sleep(0.05)
        assert provider.started == ["a", "b"]
        assert not first.done() and provider.running == 2

        provider.release("a")
        assert (await first)["songs"]
        assert await settle(lambda: provider.started == ["a", "b", "c"])

        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert provider.cancelled == ["b"]
        assert provider.slots._value == 1

        provider.release("c")
        await third
        assert provider.finished == ["a", "c"]
        assert provider.peak == 2
        assert provider.running == 0 and provider.slots._value == 2

    asyncio.run(run())


@pytest.mark.xfail(
    strict=True,
    reason="Stale searches keep both worker slots until supersession lands",
)
def test_typing_supersedes_stale_searches(catalog_service):
    client, app, _, keys = catalog_service
    provider = GatedSearchProvider()
    app.state.services.catalog.provider = provider

    def search(query):
        return body(
            get(
                catalog_service,
                "search3",
                query=query,
                c="Navic",
                apiKey=keys["alice"],
            )
        )

    with ThreadPoolExecutor(3) as pool:
        try:
            # Navic sends each paused prefix and drops the previous call.
            stale = [pool.submit(search, "d")]
            assert wait_until(lambda: "d" in provider.started)
            stale.append(pool.submit(search, "da"))
            assert wait_until(lambda: len(provider.calls) == 2)
            latest = pool.submit(search, "daft")

            # Both workers are busy with queries nobody waits for.
            assert wait_until(lambda: "daft" in provider.started)
            assert sorted(provider.cancelled) == ["d", "da"]
            for response in stale:
                assert response.result(timeout=2)["error"]["code"] == 0

            client.portal.call(provider.release, "daft")
            assert latest.result(timeout=2)["searchResult3"]["song"]
            assert provider.finished == ["daft"]
        finally:
            client.portal.call(provider.release_all)
