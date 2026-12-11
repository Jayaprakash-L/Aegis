import base64
import inspect
import json

import httpx
import pytest

import eka_core.github_write as gw
from eka_core.github_write import (
    GitHubPRClient,
    GitHubWriteError,
    commit_edits,
    create_branch,
    make_branch_name,
    open_pr,
)


def test_dry_run_default_creates_no_network_write(monkeypatch):
    monkeypatch.delenv("AEGIS_ALLOW_WRITE", raising=False)
    monkeypatch.delenv("AEGIS_WRITE_REPOS", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def fail_transport(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected network call in dry-run: {request.method} {request.url}")

    client = GitHubPRClient(http_client=httpx.Client(transport=httpx.MockTransport(fail_transport)))
    pr = client.create_pr(
        "acme/service",
        "run-1",
        {
            "root_cause": "heap too small",
            "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx2048m</jvm>"}],
        },
        attempt=0,
        fingerprint="abcd1234ef56",
        audit_head="deadbeef1234",
        verified_quotes=[("runbook", "jvm.md#1", "raise -Xmx to at least 2048m")],
        real_files={"pom.xml": "<jvm>-Xmx512m</jvm>\n"},
    )
    assert pr["dry_run"] is True
    assert pr["branch"] == "aegis/fix-abcd1234-0"
    assert pr["labels"] == ["aegis"]
    assert "deadbeef1234" in pr["body"]
    assert "Opened by Aegis; never auto-merged" in pr["body"]
    assert len(client.dry_run_records) == 1


def test_writes_refused_for_repo_not_in_allowlist(monkeypatch):
    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "acme/allowed-repo")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")

    def fail_transport(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected network call for disallowed repo: {request.method} {request.url}")

    http_client = httpx.Client(transport=httpx.MockTransport(fail_transport))
    pr_client = GitHubPRClient(http_client=http_client)
    pr = pr_client.create_pr(
        "acme/not-allowed",
        "run-2",
        {"root_cause": "bad", "edits": []},
        fingerprint="12345678",
        audit_head="head123",
    )
    assert pr["dry_run"] is True

    with pytest.raises(GitHubWriteError, match="AEGIS_WRITE_REPOS"):
        create_branch("acme/not-allowed", "aegis/fix-12345678-0", http_client=http_client)
    with pytest.raises(GitHubWriteError, match="AEGIS_WRITE_REPOS"):
        commit_edits(
            "acme/not-allowed",
            "aegis/fix-12345678-0",
            [{"path": "a.py", "old": "1", "new": "2"}],
            message="fix",
            http_client=http_client,
        )
    with pytest.raises(GitHubWriteError, match="AEGIS_WRITE_REPOS"):
        open_pr("acme/not-allowed", "aegis/fix-12345678-0", title="t", body="b", http_client=http_client)


def test_default_and_protected_branch_push_refused(monkeypatch):
    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "acme/service")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/service":
            return httpx.Response(200, json={"default_branch": "trunk"})
        if request.method == "GET" and request.url.path == "/repos/acme/service/branches/protected-rel":
            return httpx.Response(200, json={"name": "protected-rel", "protected": True})
        if request.method in {"POST", "PUT"}:
            raise AssertionError(f"Write attempted on protected/default branch: {request.url}")
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(GitHubWriteError, match="protected branch"):
        create_branch("acme/service", "main", http_client=http_client)
    with pytest.raises(GitHubWriteError, match="default branch"):
        create_branch("acme/service", "trunk", http_client=http_client)
    with pytest.raises(GitHubWriteError, match="protected branch"):
        create_branch("acme/service", "protected-rel", http_client=http_client)
    with pytest.raises(GitHubWriteError, match="default branch"):
        commit_edits(
            "acme/service",
            "trunk",
            [{"path": "pom.xml", "old": "a", "new": "b"}],
            message="fix",
            http_client=http_client,
        )


def test_pr_creation_writes_branch_commits_verified_edits_and_includes_audit_and_quotes(monkeypatch):
    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "acme/service")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")

    pom_raw = "<project>\n  <jvm>-Xmx512m</jvm>\n</project>\n"
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/repos/acme/service":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and request.url.path.startswith("/repos/acme/service/branches/"):
            return httpx.Response(404)
        if request.method == "GET" and request.url.path == "/repos/acme/service/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base-sha-000"}})
        if request.method == "POST" and request.url.path == "/repos/acme/service/git/refs":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"ref": "refs/heads/aegis/fix-cafebabe-0", "sha": "base-sha-000"}
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "GET" and request.url.path == "/repos/acme/service/contents/pom.xml":
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "sha": "blob-sha-pom",
                    "content": base64.b64encode(pom_raw.encode("utf-8")).decode("ascii"),
                },
            )
        if request.method == "PUT" and request.url.path == "/repos/acme/service/contents/pom.xml":
            body = json.loads(request.content.decode("utf-8"))
            assert body["branch"] == "aegis/fix-cafebabe-0"
            assert body["sha"] == "blob-sha-pom"
            updated = base64.b64decode(body["content"]).decode("utf-8")
            assert "<jvm>-Xmx2048m</jvm>" in updated
            return httpx.Response(200, json={"commit": {"sha": "pushed-commit-sha-1"}})
        if request.method == "POST" and request.url.path == "/repos/acme/service/pulls":
            body = json.loads(request.content.decode("utf-8"))
            assert body["head"] == "aegis/fix-cafebabe-0"
            assert body["base"] == "main"
            assert "heap too small" in body["body"]
            assert "audit-head-hash-999" in body["body"]
            assert "raise -Xmx to at least 2048m" in body["body"]
            assert "java.lang.OutOfMemoryError: Java heap space" in body["body"]
            assert "Opened by Aegis; never auto-merged" in body["body"]
            return httpx.Response(201, json={"number": 42, "html_url": "https://github.com/acme/service/pull/42"})
        if request.method == "POST" and request.url.path == "/repos/acme/service/issues/42/labels":
            body = json.loads(request.content.decode("utf-8"))
            assert body == {"labels": ["aegis"]}
            return httpx.Response(200, json=[{"name": "aegis"}])
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = GitHubPRClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    pr = client.create_pr(
        "acme/service",
        "run-42",
        {
            "root_cause": "heap too small",
            "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx2048m</jvm>"}],
        },
        attempt=0,
        fingerprint="cafebabe12345678",
        audit_head="audit-head-hash-999",
        verified_quotes=[
            ("runbook", "jvm.md#1", "raise -Xmx to at least 2048m"),
            ("log", None, "java.lang.OutOfMemoryError: Java heap space"),
        ],
    )
    assert pr["dry_run"] is False
    assert pr["number"] == 42
    assert pr["url"] == "https://github.com/acme/service/pull/42"
    assert pr["branch"] == "aegis/fix-cafebabe-0"
    assert pr["head_sha"] == "pushed-commit-sha-1"
    assert pr["labels"] == ["aegis"]
    assert ("PUT", "/repos/acme/service/contents/pom.xml") in calls
    assert ("POST", "/repos/acme/service/pulls") in calls


def test_create_pr_branches_from_failing_head_sha_and_targets_failing_branch(monkeypatch):
    """Feature-branch files must exist: branch off head_sha and PR into the failing branch, never main."""
    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "acme/service")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")

    calc_src = "def add(a, b):\n    return a - b\n"
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/repos/acme/service":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and request.url.path.startswith("/repos/acme/service/branches/"):
            return httpx.Response(404)
        if request.method == "GET" and request.url.path == "/repos/acme/service/contents/src/calc.py":
            assert request.url.params.get("ref") == "aegis/fix-cafebabe-0"
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "sha": "blob-sha-calc",
                    "content": base64.b64encode(calc_src.encode("utf-8")).decode("ascii"),
                },
            )
        if request.method == "POST" and request.url.path == "/repos/acme/service/git/refs":
            body = json.loads(request.content.decode("utf-8"))
            # Branch is created at the failing commit, not at main's tip.
            assert body == {"ref": "refs/heads/aegis/fix-cafebabe-0", "sha": "failing-sha-123"}
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "PUT" and request.url.path == "/repos/acme/service/contents/src/calc.py":
            body = json.loads(request.content.decode("utf-8"))
            assert body["branch"] == "aegis/fix-cafebabe-0"
            return httpx.Response(200, json={"commit": {"sha": "pushed-commit-sha-2"}})
        if request.method == "POST" and request.url.path == "/repos/acme/service/pulls":
            body = json.loads(request.content.decode("utf-8"))
            assert body["base"] == "demo/p3-badpin"
            assert body["head"] == "aegis/fix-cafebabe-0"
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/acme/service/pull/7"})
        if request.method == "POST" and request.url.path == "/repos/acme/service/issues/7/labels":
            return httpx.Response(200, json=[{"name": "aegis"}])
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = GitHubPRClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        context_provider=lambda: {
            "fingerprint": "cafebabe12345678",
            "base_branch": "demo/p3-badpin",
            "head_sha": "failing-sha-123",
        },
    )
    pr = client.create_pr(
        "acme/service",
        "run-7",
        {
            "root_cause": "subtraction bug",
            "edits": [{"path": "src/calc.py", "old": "return a - b", "new": "return a + b"}],
        },
        attempt=0,
    )
    assert pr["base"] == "demo/p3-badpin"
    assert pr["head_sha"] == "pushed-commit-sha-2"
    # Never assume main when the incident carries a failing branch/SHA.
    assert ("GET", "/repos/acme/service/git/ref/heads/main") not in calls


def test_create_pr_resolves_failing_branch_from_head_sha_when_branch_unknown(monkeypatch):
    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "acme/service")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")

    calc_src = "def add(a, b):\n    return a - b\n"
    pulls: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/service":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and request.url.path.startswith("/repos/acme/service/branches/"):
            return httpx.Response(404)
        if (
            request.method == "GET"
            and request.url.path == "/repos/acme/service/commits/failing-sha-456/branches-where-head"
        ):
            return httpx.Response(200, json=[{"name": "demo/p3-badpin"}])
        if request.method == "GET" and request.url.path == "/repos/acme/service/contents/src/calc.py":
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "sha": "blob-sha-calc",
                    "content": base64.b64encode(calc_src.encode("utf-8")).decode("ascii"),
                },
            )
        if request.method == "POST" and request.url.path == "/repos/acme/service/git/refs":
            body = json.loads(request.content.decode("utf-8"))
            assert body["sha"] == "failing-sha-456"
            return httpx.Response(201, json={"ref": body["ref"]})
        if request.method == "PUT":
            return httpx.Response(200, json={"commit": {"sha": "pushed-commit-sha-3"}})
        if request.method == "POST" and request.url.path == "/repos/acme/service/pulls":
            pulls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"number": 8, "html_url": "https://github.com/acme/service/pull/8"})
        if request.method == "POST" and request.url.path == "/repos/acme/service/issues/8/labels":
            return httpx.Response(200, json=[{"name": "aegis"}])
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = GitHubPRClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        context_provider=lambda: {"head_sha": "failing-sha-456"},
    )
    pr = client.create_pr(
        "acme/service",
        "run-8",
        {
            "root_cause": "subtraction bug",
            "edits": [{"path": "src/calc.py", "old": "return a - b", "new": "return a + b"}],
        },
        attempt=0,
    )
    assert pulls[0]["base"] == "demo/p3-badpin"
    assert pr["base"] == "demo/p3-badpin"


def test_commit_edits_defence_in_depth_and_no_merge_function(monkeypatch):
    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "acme/service")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")

    test_src = "def test_x():\n    assert False\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/acme/service":
            return httpx.Response(200, json={"default_branch": "main"})
        if request.method == "GET" and request.url.path.startswith("/repos/acme/service/branches/"):
            return httpx.Response(404)
        if request.method == "GET" and request.url.path == "/repos/acme/service/contents/tests/test_x.py":
            return httpx.Response(
                200,
                json={
                    "type": "file",
                    "encoding": "base64",
                    "sha": "sha-test",
                    "content": base64.b64encode(test_src.encode("utf-8")).decode("ascii"),
                },
            )
        if request.method == "PUT":
            raise AssertionError("PUT must not execute when patchguard fails")
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(GitHubWriteError, match="suppresses failure"):
        commit_edits(
            "acme/service",
            make_branch_name("abcd1234", 0),
            [
                {
                    "path": "tests/test_x.py",
                    "old": "def test_x():",
                    "new": "@pytest.mark.skipif(True, reason='skip')\ndef test_x():",
                }
            ],
            message="bad",
            http_client=http_client,
        )

    src = inspect.getsource(gw)
    assert "pulls/{pull_number}/merge" not in src
    assert "def merge" not in src
