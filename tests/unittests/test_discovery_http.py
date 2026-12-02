import importlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import subprocess
import sys
import threading
from urllib.parse import urlparse

import pytest


discovery = importlib.import_module("tap_oracle_fusion.discover")
DATASTORES_PATH = "/biacm/rest/meta/datastores"
LIMIT_ENV = "SINGER_MAX_DISCOVERED_STREAMS"
# The fixture server is plain http on loopback, which the base_url allow-list rejects.
CLI_WITHOUT_URL_CHECK = (
    "import sys, tap_oracle_fusion, tap_oracle_fusion.client as client; "
    "client.assert_safe_base_url = lambda url: url; "
    "sys.argv[0] = 'tap-oracle-fusion'; tap_oracle_fusion.main()"
)


@pytest.fixture(autouse=True)
def no_stream_limit(monkeypatch):
    monkeypatch.delenv(LIMIT_ENV, raising=False)


@pytest.fixture
def oracle_api(monkeypatch):
    monkeypatch.setattr("tap_oracle_fusion.client.assert_safe_base_url", lambda url: url)
    paths = []
    datastores = [f"Other.Store{index}" for index in range(12_385)] + [
        "Wanted.First",
        "Wanted.Second",
    ]

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            path = urlparse(self.path).path
            if path == DATASTORES_PATH:
                payload = {"dataStores": datastores}
            elif path.removeprefix(f"{DATASTORES_PATH}/") in datastores:
                payload = {"columns": [{"columnName": "Id", "dataType": "string"}]}
            else:
                self.send_error(404)
                return
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield {
                "base_url": f"http://127.0.0.1:{server.server_port}",
                "username": "test-user",
                "password": "test-password",
                "start_date": "2026-01-01T00:00:00Z",
                "request_timeout": 5,
            }, paths
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_http_discovery_rejects_oversized_selection_without_detail_requests(oracle_api, monkeypatch):
    config, paths = oracle_api
    monkeypatch.setenv(LIMIT_ENV, "10000")

    with pytest.raises(ValueError, match="Discovery selected 12,387 datastores"):
        discovery.discover(config)

    assert paths == [DATASTORES_PATH]


def test_http_discovery_fetches_only_the_filtered_datastores(oracle_api):
    config, paths = oracle_api

    catalog = discovery.discover({**config, "discovery_parents": "Wanted"})

    assert [entry.tap_stream_id for entry in catalog.streams] == [
        "wanted_first",
        "wanted_second",
    ]
    assert paths[0] == DATASTORES_PATH
    assert sorted(paths[1:]) == [
        f"{DATASTORES_PATH}/Wanted.First",
        f"{DATASTORES_PATH}/Wanted.Second",
    ]


@pytest.mark.parametrize(
    "selection, args, expected_code",
    [
        ({}, ["--discover"], 1),
        ({"discovery_parents": "Wanted"}, ["--discover"], 0),
        ({}, [], 0),
    ],
    ids=["oversized-discovery", "filtered-discovery", "connection-check"],
)
def test_cli_reports_discovery_result(oracle_api, tmp_path, selection, args, expected_code):
    config, paths = oracle_api
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({**config, **selection}), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-c", CLI_WITHOUT_URL_CHECK, "--config", str(config_path), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={**os.environ, LIMIT_ENV: "10000"},
    )

    assert result.returncode == expected_code, result.stderr
    if expected_code:
        assert result.stdout == ""
        assert "CRITICAL" in result.stderr
        assert (
            "Discovery selected 12,387 datastores, exceeding the supported limit of 10,000. "
            "Set Discovery Parents to narrow the selection."
        ) in result.stderr
        assert paths == [DATASTORES_PATH]
    elif args:
        catalog = json.loads(result.stdout)
        assert [entry["tap_stream_id"] for entry in catalog["streams"]] == [
            "wanted_first",
            "wanted_second",
        ]
        assert paths[0] == DATASTORES_PATH
        assert sorted(paths[1:]) == [
            f"{DATASTORES_PATH}/Wanted.First",
            f"{DATASTORES_PATH}/Wanted.Second",
        ]
    else:
        assert result.stdout == ""
        assert "Connection check passed" in result.stderr
        assert paths == [f"{DATASTORES_PATH}?limit=1&offset=0"]
