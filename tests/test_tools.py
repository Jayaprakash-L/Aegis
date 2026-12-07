import base64
import inspect
from types import SimpleNamespace as NS

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

import eka_core.tools as tools_mod
from eka_core.graph import build_graph
from eka_core.retrieval import HybridRetriever
from eka_core.tools import (
    GitHubReadTools,
    GitHubToolError,
    git_diff_since_last_green,
    list_files,
    read_file,
    sanitize_tool_output,
)


def test_read_file_decodes_auth_sanitizes_and_truncates(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_token_value_1234567890")
    raw_content = "line1\x00\x07\nBearer abcdefghijklmnopqrstuvwxyz12345\n" + ("x" * 5000)
    encoded = base64.b64encode(raw_content.encode("utf-8")).decode("ascii")
    seen_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer ghp_secret_token_value_1234567890"
        assert request.url.path == "/repos/acme/service/contents/pom.xml"
        assert request.url.params["ref"] == "abc123"
        return httpx.Response(200, json={"type": "file", "encoding": "base64", "content": encoded})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = read_file("acme/service", "pom.xml", ref="abc123", http_client=client)

    assert len(seen_requests) == 1
    assert "\x00" not in out
    assert "\x07" not in out
    assert "abcdefghijklmnopqrstuvwxyz12345" not in out
    assert "Bearer [REDACTED]" in out
    assert len(out) == 4000


def test_read_file_uses_custom_sanitize_function(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    encoded = base64.b64encode(("A" * 4500).encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"type": "file", "encoding": "base64", "content": encoded})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    called = []

    def custom_sanitize(text: str) -> str:
        called.append(len(text))
        return "SANITIZED:" + text

    out = read_file("acme/service", "README.md", http_client=client, sanitize=custom_sanitize)
    assert called == [4500]
    assert out.startswith("SANITIZED:")
    assert len(out) == 4000


def test_list_files_with_ref(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/repos/acme/service/contents/src"
        assert request.url.params["ref"] == "main"
        return httpx.Response(
            200,
            json=[
                {"type": "file", "path": "src/app.py"},
                {"type": "dir", "path": "src/utils"},
            ],
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = list_files("acme/service", "src", ref="main", http_client=client)
    assert out == "file src/app.py\ndir src/utils"


def test_git_diff_since_last_green(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if request.url.path == "/repos/acme/service/actions/runs":
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {"id": 20, "conclusion": "failure", "head_sha": "badsha999"},
                        {"id": 19, "conclusion": "success", "head_sha": "greensha111"},
                    ]
                },
            )
        if request.url.path == "/repos/acme/service/compare/greensha111...main":
            return httpx.Response(
                200,
                text="--- a/pom.xml\n+++ b/pom.xml\n@@ -1 +1 @@\n-<x>1</x>\n+<x>2</x>\n",
                headers={"content-type": "text/plain"},
            )
        raise AssertionError(f"Unexpected path: {request.url.path}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    diff = git_diff_since_last_green("acme/service", "main", http_client=client)
    assert "--- a/pom.xml" in diff
    assert "+<x>2</x>" in diff

    def no_green_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"workflow_runs": [{"id": 1, "conclusion": "failure", "head_sha": "bad"}]})

    client2 = httpx.Client(transport=httpx.MockTransport(no_green_handler))
    msg = git_diff_since_last_green("acme/service", "main", http_client=client2)
    assert "No previous green workflow run" in msg


def test_validation_and_http_failures_fail_closed(monkeypatch):
    secret = "ghp_super_secret_token_never_leak_123456"
    monkeypatch.setenv("GITHUB_TOKEN", secret)

    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "Not Found"})

    tools = GitHubReadTools(http_client=httpx.Client(transport=httpx.MockTransport(error_handler)))

    with pytest.raises(GitHubToolError, match="Path traversal"):
        tools.read_file("acme/service", "../.env")
    with pytest.raises(GitHubToolError, match="Path traversal"):
        tools.list_files("acme/service", "src/../../secrets")
    with pytest.raises(GitHubToolError, match="Absolute path"):
        tools.read_file("acme/service", "/etc/passwd")
    with pytest.raises(GitHubToolError, match="Absolute path"):
        tools.read_file("acme/service", r"C:\Windows\win.ini")
    with pytest.raises(GitHubToolError, match="Absolute path"):
        tools.list_files("acme/service", "/root")
    with pytest.raises(GitHubToolError, match="Invalid repository"):
        tools.read_file("invalid-repo", "pom.xml")
    with pytest.raises(GitHubToolError) as exc_info:
        tools.read_file("acme/service", "missing.txt")
    assert secret not in str(exc_info.value)


def test_p2_retrieval_and_tools_wired_into_graph_deps(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    (tmp_path / "jvm.md").write_text(
        "# Heap\nWhen a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 2048m.\n",
        encoding="utf-8",
    )
    retriever = HybridRetriever(runbooks_dir=tmp_path, use_chroma=False)
    pom_b64 = base64.b64encode(b"<jvm>-Xmx512m</jvm>").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/service/contents/pom.xml":
            return httpx.Response(200, json={"type": "file", "encoding": "base64", "content": pom_b64})
        raise AssertionError(f"Unexpected path: {request.url.path}")

    gh_tools = GitHubReadTools(http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    class StubLLM:
        def investigate_step(self, log, chunks, notes):
            if not notes:
                return {"tool": "read_file", "args": {"path": "pom.xml"}}
            return {"final": "pom.xml sets -Xmx512m"}

        def diagnose(self, log, chunks, notes, feedback):
            return {
                "root_cause": "heap too small",
                "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx2048m</jvm>"}],
                "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m"}],
                "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
            }

    gh_pr = NS(prs=[], create_pr=lambda *a, **kw: {"url": "https://x/pr/0", "branch": "eka/1"})
    audit = []
    deps = NS(
        sanitize=sanitize_tool_output,
        detect_injection=lambda s: [],
        retrieve=retriever.as_retriever(top_k=3),
        llm=StubLLM(),
        tools=gh_tools.as_dict(default_repo="acme/service", default_ref="main"),
        max_steps=2,
        llm_calls=0,
        max_llm_calls=6,
        t_match=0.99,
        t_partial=0.1,
        allowed_prefixes=None,
        github=gh_pr,
        audit=lambda *a: audit.append(a),
    )

    graph = build_graph(MemorySaver())
    res = graph.invoke(
        {"run_id": "p2-1", "tenant": "acme", "raw_log": "ERROR java.lang.OutOfMemoryError: Java heap space"},
        {"configurable": {"thread_id": "p2-wire", "deps": deps}},
    )
    assert "pom.xml" in gh_tools.read_files
    assert res["chunks"][0]["id"] == "runbook:jvm.md#1"
    assert res["grounding"]["ok"] is True
    assert res["patch_ok"] is True
    assert "__interrupt__" in res


def test_tools_module_is_strictly_read_only():
    source = inspect.getsource(tools_mod)
    for forbidden in (".post(", ".put(", ".patch(", ".delete(", "create_pr", "open_pr"):
        assert forbidden not in source
    tool_map = GitHubReadTools().as_dict()
    assert set(tool_map.keys()) == {"read_file", "list_files", "git_diff_since_last_green"}
