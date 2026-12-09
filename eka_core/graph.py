"""Stateful LangGraph pipeline. Trust boundaries are structural:
  * the LLM only ever sees READ tools (investigate node); it never holds a write tool
  * only `open_pr` can write, and only after verify -> policy -> (human interrupt)
  * the run is checkpointed per thread_id, so approval / CI result can arrive minutes or days later
All collaborators come from config['configurable']['deps'] so tests inject stubs and prod injects real ones."""
import os
import re
from langgraph.graph import StateGraph, START, END
from langgraph.types import interrupt
from .context import (
    MAX_PREFETCH_FILES,
    MAX_REQUEST_FILES,
    extract_candidate_paths,
    extract_failing_test_id,
    extract_fallback_manifests,
    extract_first_traceback_frame,
    prefetch_requested_files,
    resolve_candidates_against_tree,
    sanitize_repo_relative_path as _sanitize_repo_relative_path,
)
from .grounding import verify_grounding
from .llm import (
    CassetteNotFoundError,
    LLMBudgetError,
    LLMCallError,
    LLMError,
    consume_llm_budget,
)
from .patchguard import (
    PatchBuildError,
    edits_to_diff,
    inspect_patch,
    validate_patch,
    verify_patch_applies,
)
from .state import RunState

MAX_INVESTIGATE_STEPS = 1


def get_t_match() -> float:
    """Return auto-allow score threshold from T_MATCH env (default 1.01 -> never auto-allow)."""
    return float(os.environ.get("T_MATCH", "1.01"))


def get_t_partial() -> float:
    """Return human-confirm score threshold from T_PARTIAL env (default 0.0)."""
    return float(os.environ.get("T_PARTIAL", "0.0"))


def is_auto_allow_enabled() -> bool:
    """Auto-PR without human approval is only allowed when AEGIS_AUTO_ALLOW == '1'."""
    return os.environ.get("AEGIS_AUTO_ALLOW", "") == "1"


def gather_context(s, config):
    """Deterministic context prefetch: read up to 3 candidate files before investigate (0 LLM calls)."""
    d = D(config)
    log_text = s.get("log", "")
    step_text = s.get("step", "")
    accepted, rejected = extract_candidate_paths(step_text, log_text)
    failing_test_id = extract_failing_test_id(log_text)
    first_traceback_frame = extract_first_traceback_frame(log_text)

    notes = list(s.get("notes") or [])
    existing_paths = set(_read_files_from_notes(notes).keys())
    tools = getattr(d, "tools", {}) or {}
    read_fn = tools.get("read_file")
    read_paths: list[str] = []
    skipped: list[str] = []
    unresolved: list[str] = []

    raw_tree = getattr(d, "repo_tree", None)
    if raw_tree is None and callable(getattr(d, "get_repo_tree", None)):
        try:
            raw_tree = d.get_repo_tree()
        except Exception:
            raw_tree = None

    if raw_tree is not None:
        accepted, unresolved_acc = resolve_candidates_against_tree(accepted, raw_tree)
        unresolved.extend(unresolved_acc)

    if read_fn is not None:
        for path in accepted:
            if len(read_paths) >= MAX_PREFETCH_FILES:
                break
            if path in existing_paths:
                continue
            try:
                out = d.sanitize(str(read_fn(path=path)))[:4000]
            except Exception:
                skipped.append(path)
                continue
            notes.append({"tool": "read_file", "args": {"path": path}, "out": out})
            existing_paths.add(path)
            read_paths.append(path)

        fallbacks = extract_fallback_manifests(
            step_text,
            log_text,
            workflow_path=s.get("workflow_path"),
            existing_paths=existing_paths,
        )
        if raw_tree is not None:
            fallbacks, _ = resolve_candidates_against_tree(fallbacks, raw_tree)

        for path in fallbacks:
            if len(read_paths) >= MAX_PREFETCH_FILES:
                break
            if path in existing_paths or path in skipped:
                continue
            try:
                out = d.sanitize(str(read_fn(path=path)))[:4000]
            except Exception:
                continue
            notes.append({"tool": "read_file", "args": {"path": path}, "out": out})
            existing_paths.add(path)
            read_paths.append(path)

    if not read_paths:
        detail = "no candidate files read" if accepted else "no candidate files found"
        if not accepted and rejected:
            detail = f"no safe candidate files found (rejected {len(rejected)})"
        return {
            "notes": notes,
            "trace": [
                _t(
                    "gather_context",
                    "empty",
                    detail,
                    skipped=skipped,
                    rejected=rejected,
                    unresolved=unresolved,
                    failing_test_id=failing_test_id,
                    first_traceback_frame=first_traceback_frame,
                )
            ],
        }
    return {
        "notes": notes,
        "trace": [
            _t(
                "gather_context",
                "ok",
                f"prefetched {len(read_paths)} file(s)",
                files=read_paths,
                skipped=skipped,
                rejected=rejected,
                unresolved=unresolved,
                failing_test_id=failing_test_id,
                first_traceback_frame=first_traceback_frame,
            )
        ],
    }


def _t(node, kind, detail, **extra):
    return {"node": node, "kind": kind, "detail": detail, **extra}

def D(config):  # dependency bundle
    return config["configurable"]["deps"]

def intake_guard(s, config):
    d = D(config); log = d.sanitize(s["raw_log"]); hits = d.detect_injection(log)
    if hits:
        return {"log": log, "injection": hits, "status": "BLOCKED", "decision": "BLOCK",
                "reason": f"prompt injection: {hits}", "trace": [_t("intake_guard", "block", f"injection markers {hits}")]}
    return {"log": log, "injection": [], "trace": [_t("intake_guard", "ok", "log sanitised, no injection markers")]}

def retrieve(s, config):
    chunks = D(config).retrieve(s["tenant"], s["log"])
    top = max((c["score"] for c in chunks), default=0.0)
    return {"chunks": chunks, "top_score": top, "trace": [_t("retrieve", "ok", f"{len(chunks)} chunks, top score {top:.2f}", chunks=[c["id"] for c in chunks])]}

def _call_llm(d, fn, *args):
    before = int(getattr(d, "llm_calls", 0))
    if before >= int(getattr(d, "max_llm_calls", 6)):
        raise LLMBudgetError("llm budget")
    result = fn(*args)
    if int(getattr(d, "llm_calls", 0)) == before:
        consume_llm_budget(d)
    return result

def _llm_error_update(node, exc, trace=None):
    reason = str(exc) or "llm error"
    t = list(trace or [])
    if isinstance(exc, (LLMCallError, CassetteNotFoundError)):
        return {"status": "LLM_UNAVAILABLE", "reason": reason, "trace": t + [_t(node, "fail", reason)]}
    return {"status": "BLOCKED", "decision": "BLOCK", "reason": reason, "trace": t + [_t(node, "block", reason)]}

def investigate(s, config):
    """ReAct loop for remaining gaps only, capped at max 1 step."""
    d = D(config)
    notes = list(s.get("notes") or [])
    trace = []
    max_steps = min(int(getattr(d, "max_steps", MAX_INVESTIGATE_STEPS)), MAX_INVESTIGATE_STEPS)
    for _step in range(max_steps):
        try:
            act = _call_llm(d, d.llm.investigate_step, s["log"], s["chunks"], notes)
        except LLMError as exc:
            return {"notes": notes, **_llm_error_update("investigate", exc, trace)}
        if "final" in act:
            notes.append({"final": act["final"]}); break
        name, args = act["tool"], act.get("args", {})
        if name not in d.tools:
            trace.append(_t("investigate", "refused", f"tool {name!r} is not on the read-only allow-list")); notes.append({"refused": name}); continue
        out = d.sanitize(str(d.tools[name](**args)))[:4000]          # tool output is untrusted data too
        notes.append({"tool": name, "args": args, "out": out})
        trace.append(_t("investigate", "tool", f"{name}({args})", output=out[:300]))
    return {"notes": notes, "trace": trace or [_t("investigate", "ok", "no tool needed")]}

def route_after_investigate(s):
    return "finalize" if s.get("status") in {"BLOCKED", "LLM_UNAVAILABLE"} else "diagnose"

def diagnose(s, config):
    d = D(config)
    try:
        dx = _call_llm(d, d.llm.diagnose, s["log"], s["chunks"], s.get("notes", []), s.get("feedback", ""))
    except LLMError as exc:
        return _llm_error_update("diagnose", exc)
    n = s.get("diag_attempts", 0) + 1
    return {"diagnosis": dx, "diag_attempts": n, "feedback": "", "trace": [_t("diagnose", "ok", dx.get("root_cause", "")[:160], attempt=n)]}

def route_after_diagnose(s):
    return "finalize" if s.get("status") in {"BLOCKED", "LLM_UNAVAILABLE"} else "verify"

def _read_files_from_notes(notes):
    files = {}
    for note in notes:
        if isinstance(note, dict) and note.get("tool") == "read_file":
            path = (note.get("args") or {}).get("path", "")
            if path:
                clean = re.sub(r"^(?:a/|b/|\./)", "", str(path).strip()).lstrip("/")
                files[clean] = str(note.get("out", ""))
    return files

def verify(s, config):
    d = D(config); dx = s["diagnosis"]
    g = verify_grounding(dx, s["chunks"], s["log"])
    edits = dx.get("edits")
    if edits is None:
        edits = []
    read_files = _read_files_from_notes(s.get("notes", []))
    grounding_meta = {"ok": g.ok, "failed": g.failed, "dropped": list(g.dropped), "n": len(g.verified)}

    if not edits:
        if s["diag_attempts"] < 2:
            req_notes, fetched_req = prefetch_requested_files(
                dx.get("request_files") or [],
                getattr(d, "tools", {}) or {},
                d.sanitize,
                notes=s.get("notes", []),
                existing_paths=set(read_files.keys()),
                max_files=MAX_REQUEST_FILES,
            )
            if fetched_req and int(getattr(d, "llm_calls", 0)) < int(getattr(d, "max_llm_calls", 6)):
                req_msg = f"Loaded requested file(s): {', '.join(fetched_req)}. Re-diagnose with minimal edits or return edits=[] with manual_steps."
                if not g.ok and g.failed:
                    req_msg = f"Fix these citation problems, quote verbatim only: {'; '.join(g.failed)}. {req_msg}"
                t = [_t("verify", "request_files", f"loaded {fetched_req}", files=fetched_req, verified=len(g.verified), failed=g.failed, dropped=list(g.dropped), patch=[])]
                return {
                    "notes": req_notes,
                    "grounding": grounding_meta,
                    "patch_ok": False,
                    "feedback": req_msg,
                    "trace": t,
                }
        if not g.ok and s["diag_attempts"] < 2:
            t = [_t("verify", "fail", "grounding+patch checks", verified=len(g.verified), failed=g.failed, dropped=list(g.dropped), patch=[])]
            return {
                "grounding": grounding_meta,
                "patch_ok": False,
                "feedback": ("Fix these citation problems, quote verbatim only: " + "; ".join(g.failed)) if g.failed else "Provide verbatim citations.",
                "trace": t,
            }
        if g.ok:
            t = [_t("verify", "escalated", "no patch proposed", verified=len(g.verified), failed=g.failed, dropped=list(g.dropped), patch=[])]
            return {
                "grounding": grounding_meta,
                "patch_ok": False,
                "status": "ESCALATED",
                "reason": "no patch proposed",
                "trace": t,
            }
        p_ok, p_reasons = False, ["no patch proposed"]
    else:
        edit_paths = [re.sub(r"^(?:a/|b/|\./)", "", str(e.get("path", "")).strip()).lstrip("/") for e in edits]
        if any(p not in read_files for p in edit_paths):
            p_ok, p_reasons = False, ["patch targets unread file"]
        else:
            try:
                diff = edits_to_diff(edits, read_files)
            except PatchBuildError as exc:
                p_ok, p_reasons = False, [str(exc)]
            else:
                patch_info = inspect_patch(diff, d.allowed_prefixes)
                p_ok, p_reasons = bool(patch_info["ok"]), list(patch_info["reasons"])
                dx = {
                    **dx,
                    "diff": diff,
                    "labels": list(patch_info["labels"]),
                    "requires_human_approval": bool(patch_info["requires_human_approval"]),
                }
                if p_ok:
                    a_ok, a_reasons = verify_patch_applies(diff, read_files)
                    if not a_ok:
                        p_ok = False
                        p_reasons.extend(a_reasons)

    t = [_t("verify", "ok" if g.ok and p_ok else "fail", "grounding+patch checks",
            verified=len(g.verified), failed=g.failed, dropped=list(g.dropped), patch=p_reasons)]
    out = {"diagnosis": dx, "grounding": grounding_meta, "patch_ok": p_ok, "trace": t}
    if not g.ok and s["diag_attempts"] < 2:                              # one self-correction round
        out["feedback"] = ("Fix these citation problems, quote verbatim only: " + "; ".join(g.failed)) if g.failed else "Provide verbatim citations."
    elif not (g.ok and p_ok):                                            # out of retries: hard stop, fail closed
        out.update(status="BLOCKED", decision="BLOCK",
                   reason="; ".join(g.failed + p_reasons) or "no verified citation (no citation, no action)")
    return out

def route_after_verify(s):
    if s["grounding"]["ok"] and s["patch_ok"]: return "policy"
    if s.get("feedback") and (not s["grounding"]["ok"] or not s["patch_ok"]): return "diagnose"
    return "finalize"

def policy(s, config):
    d = D(config)
    t_match = float(getattr(d, "t_match", get_t_match()))
    t_partial = float(getattr(d, "t_partial", get_t_partial()))
    auto_allow = is_auto_allow_enabled()
    dx = s.get("diagnosis") or {}
    requires_human = bool(dx.get("requires_human_approval")) or bool(
        dx.get("diff") and inspect_patch(str(dx["diff"]), getattr(d, "allowed_prefixes", None)).get("requires_human_approval")
    )
    if not (s["grounding"]["ok"] and s["patch_ok"]):
        dec, why = "BLOCK", "no verified citation or unsafe patch (no citation, no action)"
    elif requires_human:
        dec, why = "CONFIRM", "modifies tests: human approval required"
    elif auto_allow and s["top_score"] >= t_match:
        dec, why = "ALLOW", f"score {s['top_score']:.2f} >= {t_match}"
    elif s["top_score"] >= t_partial:
        why = (
            f"score {s['top_score']:.2f} in partial band"
            if auto_allow or s["top_score"] < t_match
            else "auto-allow disabled (AEGIS_AUTO_ALLOW!=1); human approval required"
        )
        dec = "CONFIRM"
    else:
        dec, why = "BLOCK", f"score {s['top_score']:.2f} below {t_partial}: escalate to human"
    return {"decision": dec, "reason": why, "trace": [_t("policy", dec.lower(), why)]}

def route_after_policy(s):
    return {"ALLOW": "open_pr", "CONFIRM": "approval"}.get(s["decision"], "finalize")

def approval(s, config):
    ans = interrupt({"kind": "approval", "diagnosis": s["diagnosis"], "reason": s["reason"]})   # graph pauses; state is checkpointed
    ok = bool(ans.get("approved"))
    return {"approval": ans, "trace": [_t("approval", "approved" if ok else "rejected", f"by {ans.get('by','?')}")],
            **({} if ok else {"status": "REJECTED"})}

def route_after_approval(s):
    return "open_pr" if s.get("approval", {}).get("approved") else "finalize"

def open_pr(s, config):
    pr = D(config).github.create_pr(s["tenant"], s["run_id"], s["diagnosis"], attempt=s.get("ci_attempts", 0))
    return {"pr": pr, "status": "PR_OPENED", "trace": [_t("open_pr", "ok", pr["url"])]}

def await_ci(s, config):
    """Closed loop: wait for the repo's OWN CI to judge our patch. A workflow_run webhook resumes this."""
    res = interrupt({"kind": "await_ci", "branch": s["pr"]["branch"]})
    ok = res.get("conclusion") == "success"
    out = {"ci": res, "trace": [_t("await_ci", "pass" if ok else "fail", res.get("conclusion", "?"))]}
    if ok: out["status"] = "VERIFIED"
    else:
        n = s.get("ci_attempts", 0) + 1; out["ci_attempts"] = n
        out["feedback"] = "CI failed on your patch. Log tail: " + res.get("log", "")[-1500:]
        out["status"] = "RETRY" if n < 2 else "ESCALATED_CI_FAILED"
    return out

def route_after_ci(s):
    return "diagnose" if s["status"] == "RETRY" else "finalize"

def finalize(s, config):
    d = D(config); st = s.get("status") or ("BLOCKED" if s.get("decision") == "BLOCK" else "DONE")
    d.audit(s["tenant"], s["run_id"], st, s.get("reason", ""))
    return {"status": st, "trace": [_t("finalize", "done", st)]}

def build_graph(checkpointer):
    g = StateGraph(RunState)
    for n, f in [("intake_guard", intake_guard), ("retrieve", retrieve), ("gather_context", gather_context), ("investigate", investigate), ("diagnose", diagnose),
                 ("verify", verify), ("policy", policy), ("approval", approval), ("open_pr", open_pr), ("await_ci", await_ci), ("finalize", finalize)]:
        g.add_node(n, f)
    g.add_edge(START, "intake_guard")
    g.add_conditional_edges("intake_guard", lambda s: "finalize" if s.get("injection") else "retrieve", {"finalize": "finalize", "retrieve": "retrieve"})
    g.add_edge("retrieve", "gather_context")
    g.add_edge("gather_context", "investigate")
    g.add_conditional_edges("investigate", route_after_investigate, {"diagnose": "diagnose", "finalize": "finalize"})
    g.add_conditional_edges("diagnose", route_after_diagnose, {"verify": "verify", "finalize": "finalize"})
    g.add_conditional_edges("verify", route_after_verify, {"policy": "policy", "diagnose": "diagnose", "finalize": "finalize"})
    g.add_conditional_edges("policy", route_after_policy, {"open_pr": "open_pr", "approval": "approval", "finalize": "finalize"})
    g.add_conditional_edges("approval", route_after_approval, {"open_pr": "open_pr", "finalize": "finalize"})
    g.add_edge("open_pr", "await_ci")
    g.add_conditional_edges("await_ci", route_after_ci, {"diagnose": "diagnose", "finalize": "finalize"})
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer)
