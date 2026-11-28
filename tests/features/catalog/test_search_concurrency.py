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

        def lookup(query="daft", user_id=1, client=None, kinds=("songs",)):
            searcher = None if client is None else (user_id, client)
            return asyncio.create_task(
                catalog.search(
                    user_id,
                    query,
                    list(kinds),
                    20,
                    dict.fromkeys(kinds, 20),
                    searcher,
                )
            )

        try:
            await scenario(catalog, provider, lookup)
        finally:
            provider.release_all()
        assert await settle(lambda: provider.running == 0)
        assert catalog.search_lookups == {} and catalog.searchers == {}
        assert provider.slots._value == 2

    asyncio.run(run())


async def superseded(task):
    with pytest.raises(CatalogError) as error:
        await asyncio.wait_for(task, 1)
    assert error.value.code == 0
    assert error.value.message == "Search superseded by a newer search"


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


def test_typing_replaces_the_query_and_frees_its_workers(tmp_path):
    async def scenario(catalog, provider, lookup):
        stale = [lookup("d", client="Navic")]
        assert await settle(lambda: provider.started == ["d"])
        stale.append(lookup("da", client="Navic"))
        assert await settle(lambda: provider.started == ["d", "da"])
        # Both workers are busy; the newest query must not queue behind them.
        latest = lookup("daft", client="Navic")
        for task in stale:
            await superseded(task)
        assert await settle(lambda: "daft" in provider.started)
        assert sorted(provider.cancelled) == ["d", "da"]
        assert list(catalog.searchers) == [(1, "Navic")]
        provider.release("daft")
        assert (await latest)["song"]
        assert provider.finished == ["daft"]

    shared_search(tmp_path, scenario)


def test_same_query_in_several_kinds_is_not_superseded(tmp_path):
    async def scenario(catalog, provider, lookup):
        requests = [
            lookup("hotel", client="Feishin", kinds=[kind])
            for kind in ("artists", "albums", "songs", "songs")
        ]
        assert await settle(lambda: len(provider.started) == 2)
        provider.release("hotel")
        results = await asyncio.gather(*requests)
        assert results[2] == results[3] and results[2]["song"]
        assert len(provider.calls) == 3 and provider.cancelled == []

    shared_search(tmp_path, scenario)


def test_other_clients_and_users_do_not_supersede(tmp_path):
    async def scenario(catalog, provider, lookup):
        daft = lookup("daft", client="Navic")
        assert await settle(lambda: provider.started == ["daft"])
        others = [
            lookup("punk", client="Feishin"),
            lookup("punk", user_id=2, client="Navic"),
        ]
        assert await settle(lambda: len(catalog.searchers) == 3)
        provider.release("daft", "punk")
        assert (await daft)["song"]
        await asyncio.gather(*others)
        assert provider.cancelled == []

    shared_search(tmp_path, scenario)


def test_shared_lookup_continues_for_a_request_not_superseded(tmp_path):
    async def scenario(catalog, provider, lookup):
        navic = lookup("daft", client="Navic")
        feishin = lookup("daft", client="Feishin")
        assert await settle(lambda: provider.started == ["daft"])
        newer = lookup("daft punk", client="Navic")
        await superseded(navic)
        await asyncio.sleep(0.05)
        assert provider.cancelled == [] and not feishin.done()
        provider.release("daft", "daft punk")
        assert (await feishin)["song"]
        await newer
        assert provider.finished == ["daft", "daft punk"]

    shared_search(tmp_path, scenario)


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


def navic_search(catalog_service, query, method="search3"):
    _, _, _, keys = catalog_service
    return body(
        get(
            catalog_service,
            method,
            query=query,
            c="Navic",
            apiKey=keys["alice"],
        )
    )


@pytest.mark.parametrize("method", ["search2", "search3"])
def test_newer_request_supersedes_older_one(catalog_service, method):
    client, app, _, _ = catalog_service
    provider = GatedSearchProvider()
    app.state.services.catalog.provider = provider
    with ThreadPoolExecutor(2) as pool:
        try:
            older = pool.submit(navic_search, catalog_service, "daft", method)
            assert wait_until(lambda: "daft" in provider.started)
            newer = pool.submit(
                navic_search, catalog_service, "daft punk", method
            )
            assert older.result(timeout=2)["error"]["code"] == 0
            client.portal.call(provider.release, "daft punk")
            result = newer.result(timeout=2)
            name = "searchResult2" if method == "search2" else "searchResult3"
            assert result["status"] == "ok" and result[name]["song"]
            assert provider.cancelled == ["daft"]
        finally:
            client.portal.call(provider.release_all)
    assert app.state.services.catalog.searchers == {}


def test_empty_query_neither_supersedes_nor_is_superseded(catalog_service):
    client, app, _, _ = catalog_service
    provider = GatedSearchProvider()
    catalog = app.state.services.catalog
    catalog.provider = provider
    with ThreadPoolExecutor(2) as pool:
        try:
            pending = pool.submit(navic_search, catalog_service, "daft")
            assert wait_until(lambda: "daft" in provider.started)
            for query in ("", '""', "  "):
                library = pool.submit(navic_search, catalog_service, query)
                assert library.result(timeout=2)["searchResult3"] == {
                    "artist": [],
                    "album": [],
                    "song": [],
                }
            # The pending search is still the searcher's only record.
            alice = app.state.services.accounts.user("alice")["id"]
            assert list(catalog.searchers) == [(alice, "Navic")]
            assert catalog.searchers[alice, "Navic"]["query"] == "daft"
            assert provider.cancelled == [] and not pending.done()
            client.portal.call(provider.release, "daft")
            assert pending.result(timeout=2)["searchResult3"]["song"]

            library = pool.submit(navic_search, catalog_service, "")
            assert library.result(timeout=2)["status"] == "ok"
            assert catalog.searchers == {}
        finally:
            client.portal.call(provider.release_all)
