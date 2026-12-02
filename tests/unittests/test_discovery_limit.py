import importlib
from unittest import mock

import pytest


discovery = importlib.import_module("tap_oracle_fusion.discover")
LIMIT_ENV = "SINGER_MAX_DISCOVERED_STREAMS"


@pytest.fixture(autouse=True)
def no_stream_limit(monkeypatch):
    monkeypatch.delenv(LIMIT_ENV, raising=False)


@pytest.fixture
def stream_limit(monkeypatch):
    monkeypatch.setenv(LIMIT_ENV, "10000")


@pytest.fixture
def oracle_client():
    with mock.patch("tap_oracle_fusion.discover.OracleClient") as client_class:
        yield client_class.return_value


@pytest.mark.usefixtures("stream_limit")
@pytest.mark.parametrize("workers", [1, 8])
@pytest.mark.parametrize(
    "selection",
    [{}, {"discovery_parents": "A"}, {"discovery_limit": "10001"}],
    ids=["unfiltered", "oversized-parent", "oversized-explicit-limit"],
)
def test_rejects_oversized_selection_before_workers_or_details(oracle_client, workers, selection):
    oracle_client.get.return_value = {
        "dataStores": [f"A.Store{index}" for index in range(10_001)]
    }
    runner = discovery.BICCDiscoveryRunner(
        {"base_url": "https://example", "discovery_workers": workers, **selection}
    )

    with (
        mock.patch.object(runner, "_build_entries_sequential", return_value=[]) as sequential,
        mock.patch.object(runner, "_build_entries_threaded", return_value=[]) as threaded,
        pytest.raises(ValueError) as error,
    ):
        runner.discover()

    assert str(error.value) == (
        "Discovery selected 10,001 datastores, exceeding the supported limit of 10,000. "
        "Set Discovery Parents to narrow the selection."
    )
    oracle_client.get.assert_called_once_with(discovery.BICC_DATASTORES_PATH)
    sequential.assert_not_called()
    threaded.assert_not_called()


def test_takes_the_limit_from_the_environment(oracle_client, monkeypatch):
    monkeypatch.setenv(LIMIT_ENV, "2")
    oracle_client.get.return_value = {"dataStores": ["A.One", "A.Two", "A.Three"]}
    runner = discovery.BICCDiscoveryRunner({"base_url": "https://example"})

    with pytest.raises(ValueError) as error:
        runner.discover()

    assert str(error.value) == (
        "Discovery selected 3 datastores, exceeding the supported limit of 2. "
        "Set Discovery Parents to narrow the selection."
    )
    oracle_client.get.assert_called_once_with(discovery.BICC_DATASTORES_PATH)


@pytest.mark.parametrize(
    "value",
    [None, "", "many", "0", "-1"],
    ids=["unset", "empty", "not-a-number", "zero", "negative"],
)
def test_discovers_every_candidate_without_a_valid_limit(oracle_client, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(LIMIT_ENV, value)
    names = [f"A.Store{index}" for index in range(10_001)]
    oracle_client.get.return_value = {"dataStores": names}
    runner = discovery.BICCDiscoveryRunner(
        {"base_url": "https://example", "discovery_workers": 1}
    )

    with mock.patch.object(runner, "_build_entries_sequential", return_value=[]) as sequential:
        runner.discover()

    sequential.assert_called_once_with(names)


@pytest.mark.usefixtures("stream_limit")
@pytest.mark.parametrize("workers", [1, 8])
@pytest.mark.parametrize("extra_entries", [[], ["a.store0", "", None, {}]])
def test_accepts_exactly_10000_distinct_candidates(oracle_client, workers, extra_entries):
    names = [f"A.Store{index}" for index in range(10_000)]
    oracle_client.get.return_value = {"dataStores": names + extra_entries}
    runner = discovery.BICCDiscoveryRunner(
        {"base_url": "https://example", "discovery_workers": workers}
    )

    with (
        mock.patch.object(runner, "_build_entries_sequential", return_value=[]) as sequential,
        mock.patch.object(runner, "_build_entries_threaded", return_value=[]) as threaded,
    ):
        runner.discover()

    builder = sequential if workers == 1 else threaded
    other_builder = threaded if workers == 1 else sequential
    builder.assert_called_once_with(names)
    other_builder.assert_not_called()
    oracle_client.get.assert_called_once_with(discovery.BICC_DATASTORES_PATH)


@pytest.mark.usefixtures("stream_limit")
@pytest.mark.parametrize(
    "selection, expected_name",
    [
        ({"discovery_parents": "wanted"}, "Wanted.Store"),
        ({"datastores": ["Wanted.Store"]}, "Wanted.Store"),
        ({"discovery_limit": "1"}, "Other.Store0"),
        (
            {
                "discovery_parents": "Wanted",
                "datastores": ["Other.Store0", "Wanted.Store"],
            },
            "Wanted.Store",
        ),
    ],
    ids=["parent", "datastore", "explicit-limit", "intersection"],
)
def test_applies_filters_before_the_guard(oracle_client, selection, expected_name):
    names = [f"Other.Store{index}" for index in range(10_000)] + ["Wanted.Store"]

    def get(path):
        if path == discovery.BICC_DATASTORES_PATH:
            return {"dataStores": names}
        return {"columns": [{"columnName": "Id", "dataType": "string"}]}

    oracle_client.get.side_effect = get

    catalog = discovery.discover({"base_url": "https://example", **selection})

    assert [entry.tap_stream_id for entry in catalog.streams] == [
        expected_name.lower().replace(".", "_")
    ]
    assert oracle_client.get.call_args_list == [
        mock.call(discovery.BICC_DATASTORES_PATH),
        mock.call(f"{discovery.BICC_DATASTORES_PATH}/{expected_name}"),
    ]


@pytest.mark.usefixtures("stream_limit")
def test_sync_resource_map_does_not_apply_the_discovery_guard(oracle_client):
    names = [f"A.Store{index}" for index in range(10_001)]
    oracle_client.get.return_value = {"dataStores": names}

    resources = discovery.get_stream_resource_map({"base_url": "https://example"})

    assert len(resources) == 10_001
    assert resources["a_store10000"] == f"{discovery.BICC_DATASTORES_PATH}/A.Store10000"
    oracle_client.get.assert_called_once_with(discovery.BICC_DATASTORES_PATH)
