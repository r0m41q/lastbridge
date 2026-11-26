import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from support.build_accounts import make_accounts
from support.build_catalog import make_catalog
from support.catalog import body, get
from support.search import GatedSearchProvider, settle, wait_until

from lastbridge.shared.errors import CatalogError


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


def shared_search(tmp_path, scenario):
    """Run scenario(catalog, provider, lookup) against a gated provider."""

    async def run():
        provider = GatedSearchProvider()
        catalog = make_catalog(make_accounts(tmp_path), provider)

        def lookup(query="daft", user_id=1):
            return asyncio.create_task(
                catalog.search(user_id, query, ["songs"], 20, {"songs": 20})
            )

        try:
            await scenario(catalog, provider, lookup)
        finally:
            provider.release_all()
        assert await settle(lambda: provider.running == 0)
        assert catalog.search_lookups == {}
        assert provider.slots._value == 2

    asyncio.run(run())


def test_identical_concurrent_searches_share_one_lookup(tmp_path):
    async def scenario(catalog, provider, lookup):
        first, second = lookup(), lookup()
        assert await settle(lambda: provider.started == ["daft"])
        assert len(catalog.search_lookups) == 1
        provider.release("daft")
        results = await asyncio.gather(first, second)
        assert results[0] == results[1] and results[0]["song"]
        assert len(provider.calls) == 1

    shared_search(tmp_path, scenario)


def test_shared_lookup_outlives_one_cancelled_waiter(tmp_path):
    async def scenario(catalog, provider, lookup):
        leaving, staying = lookup(), lookup()
        assert await settle(lambda: provider.started == ["daft"])
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        await asyncio.sleep(0.05)
        assert provider.cancelled == [] and not staying.done()
        provider.release("daft")
        assert (await staying)["song"]
        assert provider.finished == ["daft"] and len(provider.calls) == 1

    shared_search(tmp_path, scenario)


def test_lookup_is_cancelled_when_every_waiter_leaves(tmp_path):
    async def scenario(catalog, provider, lookup):
        waiters = [lookup(), lookup()]
        assert await settle(lambda: provider.started == ["daft"])
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        assert catalog.search_lookups == {}
        assert await settle(lambda: provider.cancelled == ["daft"])
        assert catalog.searches == {}

    shared_search(tmp_path, scenario)


def test_lookup_error_reaches_every_waiter_and_is_not_cached(tmp_path):
    async def scenario(catalog, provider, lookup):
        waiters = [lookup(), lookup()]
        assert await settle(lambda: provider.started == ["daft"])
        provider.fail("daft", CatalogError(0, "Metadata provider unavailable"))
        for result in await asyncio.gather(*waiters, return_exceptions=True):
            assert isinstance(result, CatalogError)
            assert result.message == "Metadata provider unavailable"
        assert catalog.search_lookups == {} and catalog.searches == {}
        provider.errors.clear()
        assert (await lookup())["song"]
        assert len(provider.calls) == 2

    shared_search(tmp_path, scenario)


def test_identical_searches_of_different_users_do_not_share(tmp_path):
    async def scenario(catalog, provider, lookup):
        alice, bob = lookup(user_id=1), lookup(user_id=2)
        assert await settle(lambda: len(provider.started) == 2)
        assert len(catalog.search_lookups) == 2
        provider.release("daft")
        await asyncio.gather(alice, bob)
        assert len(provider.calls) == 2

    shared_search(tmp_path, scenario)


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
