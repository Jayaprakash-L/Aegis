import io
import zipfile

import httpx

from eka_core.ingest import GitHubActionsAdapter, RawFailure, SourceAdapter
from eka_core.tools import GitHubReadTools


def _zip_bytes(entries: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in entries.items():
            zf.writestr(name, text)
    return buf.getvalue()


def test_github_actions_adapter_lists_failed_runs_and_downloads_logs(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-tok")
    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/repos/acme/service/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 101,
                            "name": "CI",
                            "conclusion": "success",
                            "head_sha": "sha-pass",
                            "created_at": "2026-12-07T10:00:00Z",
                        },
                        {
                            "id": 102,
                            "name": "CI",
                            "conclusion": "failure",
                            "head_sha": "sha-fail-1",
                            "head_branch": "demo/p3-badpin",
                            "created_at": "2026-12-07T11:00:00Z",
                        },
                        {
                            "id": 100,
                            "name": "CI",
                            "conclusion": "failure",
                            "head_sha": "sha-old",
                            "created_at": "2026-12-06T09:00:00Z",
                        },
                    ]
                },
            )
        if request.url.path == "/repos/acme/service/actions/runs/102/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {"id": 501, "name": "lint", "conclusion": "success", "steps": []},
                        {
                            "id": 502,
                            "name": "test",
                            "conclusion": "failure",
                            "steps": [
                                {"name": "Checkout", "conclusion": "success"},
                                {"name": "Run pytest", "conclusion": "failure"},
                            ],
                        },
                    ]
                },
            )
        if request.url.path == "/repos/acme/service/actions/jobs/502/logs":
            return httpx.Response(200, text="ERROR: pytest failed with exit code 1\n")
        raise AssertionError(f"Unexpected path: {request.url.path}")

    tools = GitHubReadTools(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    adapter: SourceAdapter = GitHubActionsAdapter("acme/service", tools=tools)
    failures = adapter.fetch_failures(since="2026-12-07T00:00:00Z")

    assert len(failures) == 1
    f = failures[0]
    assert isinstance(f, RawFailure)
    assert f.source == "github_actions"
    assert f.project == "acme/service"
    assert f.failure_id == "102:502"
    assert f.repo == "acme/service"
    assert f.commit_sha == "sha-fail-1"
    assert f.head_branch == "demo/p3-badpin"
    assert f.step == "Run pytest"
    assert "pytest failed" in f.log
    assert "/repos/acme/service/actions/runs/101/jobs" not in seen_paths


def test_github_actions_adapter_handles_zipped_run_logs(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-tok")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/service/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {"id": 200, "name": "Build", "conclusion": "timed_out", "head_sha": "sha-200"}
                    ]
                },
            )
        if request.url.path == "/repos/acme/service/actions/runs/200/jobs":
            return httpx.Response(200, json={"jobs": []})
        if request.url.path == "/repos/acme/service/actions/runs/200/logs":
            return httpx.Response(200, content=_zip_bytes({"1_build.txt": "Error: build timed out"}))
        raise AssertionError(f"Unexpected path: {request.url.path}")

    adapter = GitHubActionsAdapter(
        "acme/service",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    failures = adapter.fetch_failures()
    assert len(failures) == 1
    assert failures[0].failure_id == "200"
    assert failures[0].step == "Build"
    assert "Error: build timed out" in failures[0].log


def test_github_actions_adapter_follows_302_blob_redirect(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-tok")
    blob_url = "https://productionresultssa10.blob.core.windows.net/logs/job.txt?sig=fake"
    seen_hosts = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.path == "/repos/acme/service/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {"id": 300, "name": "CI", "conclusion": "failure", "head_sha": "sha-300"}
                    ]
                },
            )
        if request.url.path == "/repos/acme/service/actions/runs/300/jobs":
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 901,
                            "name": "test",
                            "conclusion": "failure",
                            "steps": [{"name": "Run tests", "conclusion": "failure"}],
                        }
                    ]
                },
            )
        if request.url.path == "/repos/acme/service/actions/jobs/901/logs":
            assert request.headers.get("Authorization") == "Bearer test-tok"
            return httpx.Response(302, headers={"Location": blob_url})
        if str(request.url) == blob_url:
            assert "Authorization" not in request.headers
            return httpx.Response(200, text="ERROR: redirect log retrieved\n")
        raise AssertionError(f"Unexpected URL: {request.url}")

    adapter = GitHubActionsAdapter(
        "acme/service",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    failures = adapter.fetch_failures()
    assert len(failures) == 1
    assert failures[0].failure_id == "300:901"
    assert failures[0].log == "ERROR: redirect log retrieved\n"
    assert "productionresultssa10.blob.core.windows.net" in seen_hosts
