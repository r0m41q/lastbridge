import asyncio
from types import SimpleNamespace

from support.build_accounts import make_accounts
from support.build_catalog import make_catalog
from support.search import PagedSearchProvider

from lastbridge.features.catalog.application import service as catalog_module


def searcher(tmp_path, provider):
    catalog = make_catalog(make_accounts(tmp_path), provider)

    def search(kinds, depth, needed, user_id=1, query="daft"):
        return asyncio.run(
            catalog.search(user_id, query, kinds, depth, needed)
        )

    return catalog, search


def test_shallow_snapshot_is_deepened_once_for_later_pages(tmp_path):
    provider = PagedSearchProvider(60)
    catalog, search = searcher(tmp_path, provider)
    first = search(["songs"], 20, {"songs": 20})
    assert len(first["song"]) == 20
    assert [c["limit"] for c in provider.calls] == [20]

    second = search(["songs"], 100, {"songs": 40})
    assert len(second["song"]) == 60
    assert second["song"][:20] == first["song"]
    third = search(["songs"], 100, {"songs": 60})
    again = search(["songs"], 20, {"songs": 20})
    assert third is second and again is second
    assert [c["limit"] for c in provider.calls] == [20, 100]
    assert len(catalog.searches) == 1


def test_exhausted_shallow_snapshot_serves_deeper_pages(tmp_path):
    provider = PagedSearchProvider(3)
    _, search = searcher(tmp_path, provider)
    first = search(["songs"], 20, {"songs": 20})
    assert search(["songs"], 100, {"songs": 21}) is first
    assert len(first["song"]) == 3
    assert [c["limit"] for c in provider.calls] == [20]


def test_snapshot_reuse_is_decided_per_kind(tmp_path):
    provider = PagedSearchProvider(60)
    _, search = searcher(tmp_path, provider)
    kinds = ["artists", "songs"]
    first = search(kinds, 20, {"artists": 20, "songs": 20})
    # Artists ran out; songs stay within the shallow snapshot's depth.
    assert search(kinds, 100, {"artists": 40, "songs": 20}) is first
    assert len(provider.calls) == 1
    search(kinds, 100, {"artists": 20, "songs": 21})
    assert [c["limit"] for c in provider.calls] == [20, 100]


def test_missing_exhaustion_report_refetches(tmp_path):
    provider = PagedSearchProvider(3, report_exhausted=False)
    _, search = searcher(tmp_path, provider)
    search(["songs"], 20, {"songs": 20})
    search(["songs"], 100, {"songs": 21})
    assert [c["limit"] for c in provider.calls] == [20, 100]


def test_search_snapshots_keep_size_and_age_bounds(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(
        catalog_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 0),
    )
    provider = PagedSearchProvider(60)
    catalog, search = searcher(tmp_path, provider)
    for user_id in range(33):
        search(["songs"], 20, {"songs": 20}, user_id)
    # Deepening the oldest snapshot refreshes its age and LRU position.
    search(["songs"], 100, {"songs": 40}, user_id=1)
    search(["songs"], 20, {"songs": 20}, user_id=33)
    assert len(catalog.searches) == 32
    assert (1, "daft", ("songs",)) in catalog.searches
    assert (2, "daft", ("songs",)) not in catalog.searches
    calls = len(provider.calls)

    clock[0] += 59
    search(["songs"], 100, {"songs": 40}, user_id=1)
    assert len(provider.calls) == calls
    clock[0] += 2
    search(["songs"], 20, {"songs": 20}, user_id=1)
    assert len(provider.calls) == calls + 1
    assert provider.calls[-1]["limit"] == 20
    assert len(catalog.searches) == 1
