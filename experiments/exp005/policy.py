"""EXP-005 paired policy. No CLI or implicit model calls.

Use one Workflow per arm, with an empty state directory and a disposable public
workspace. The host supplies a metered generation adapter, a public-only
patch evaluator, and a read-only answer verifier. Never pass hidden feedback.
"""
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable
import hashlib
import json
import math
import time

import synapse_core.providers.config as providers
import synapse_core.solver as solver
from synapse_core.core.engine import Engine
from synapse_core.storage.task_repository import get_task


class EvaluationError(RuntimeError):
    """Infrastructure or accounting failure. Retain the pair for investigation."""


@dataclass(frozen=True)
class PublicResult:
    # The host supplies the digest of the actual normalized source snapshot.
    digest: str
    passed: bool
    feedback: str
    failures: tuple[tuple[str, str], ...] = ()
    complete: bool = True
    tests_run: int = 0


@dataclass
class Stage:
    arm: str
    clock: Callable[[], float] = time.monotonic
    calls: int = 0
    tokens: int = 0
    diagnosed: bool = False
    reviewed: bool = False
    previous: tuple | None = None
    first_pass: bool | None = None
    events: list = field(default_factory=list)

    def __post_init__(self):
        if self.arm not in ("A", "B"):
            raise ValueError("Unknown arm")
        self.deadline = self.clock() + 1200

    def allowance(self, role):
        # Reserve one repair slot and at least 1,024 tokens / 60 s after diagnosis.
        diagnostic = role == "diagnose"
        slots = 5 - self.calls
        left = 16384 - self.tokens
        seconds = math.floor(self.deadline - self.clock())
        if diagnostic:
            if self.arm != "B" or self.diagnosed or slots < 2 or left < 1536 or seconds < 90:
                return 0, 0
            return min(2048, left - 1024), min(180, seconds - 60)
        if slots < 1 or seconds < 1 or left <= 0:
            return 0, 0
        return min(8192, left), seconds

    def observe(self, result):
        if result.complete and self.first_pass is None:
            self.first_pass = result.passed
        if result.passed:
            return "done"
        signature = frozenset(result.failures)
        if not result.complete or not signature or not result.digest:
            self.previous = None
        elif self.previous != (result.digest, signature):
            repeat = self.previous and self.previous[0] != result.digest and self.previous[1] == signature
            self.previous = (result.digest, signature)
            if repeat and self.allowance("diagnose")[0]:
                return "diagnose"
        return "repair" if self.allowance("repair")[0] else "stop"


class _MeteredEngine(Engine):
    """Charge only real requests. Engine cache hits never enter this method."""

    def _generate(self, task, parent_feedback, provider):
        stage = self.stage
        cap, seconds = stage.allowance(self.role)
        if not cap:
            raise EvaluationError("No generation allowance")
        if self.role == "diagnose":
            stage.diagnosed = True
        stage.calls += 1
        event = stage.events[-1]
        event.update(cap=cap, charged=cap, state="reserved")
        stage.tokens += cap
        self.persist()
        try:
            response = self.generate_fn(
                task, parent_feedback, dict(provider, timeout=min(seconds, provider.get("timeout") or seconds)),
                output_cap=cap,
            )
        except TimeoutError:
            event.update(state="timeout", finish="timeout")
            self.persist()
            return dict(output="", tokens=0, error="Generation timed out", ms=0)
        used = response.get("completion_tokens")
        if type(used) is not int or not 0 <= used <= cap:
            raise EvaluationError("Missing or invalid completion usage. Reservation retained")
        stage.tokens -= cap - used
        finish = response.get("finish_reason")
        event.update(state="received", charged=used, finish=finish,
                     prompt_tokens=response.get("prompt_tokens"),
                     cached_tokens=response.get("cached_tokens"))
        self.persist()
        if not response.get("output", "").strip() or finish != "stop" or used == 0:
            return dict(response, error=response.get("error") or "Incomplete output")
        return response

    def persist(self):
        with self.connect(True) as db:
            db.execute("INSERT OR REPLACE INTO exp005_events VALUES (?,?,?)",
                       (self.stage_number, len(self.stage.events),
                        json.dumps(self.stage.events[-1], ensure_ascii=False)))


class Workflow:
    """Single-threaded host controller, internally using real queue and Solver records."""

    def __init__(self, state_dir, workspace, arm, writable, *, worker, generate, clock=time.monotonic):
        self.arm = arm
        self.clock = clock
        self.files = tuple(sorted(set(writable)))
        self.workspace = Path(workspace).resolve(strict=True)
        state = Path(state_dir).resolve()
        if arm not in ("A", "B") or not self.files or state.is_relative_to(self.workspace):
            raise ValueError("Invalid arm, files, or state location")
        for name in self.files:
            p = PurePosixPath(name)
            target = self.workspace / name
            if (p.as_posix() != name or p.is_absolute() or ".." in p.parts or "\\" in name or ":" in name
                    or not p.parts or p.parts[0] != "src" or p.suffix != ".py"
                    or not target.is_file() or target.resolve() != target):
                raise ValueError("Only regular files under the public src tree may be edited")
        state.mkdir(parents=True, exist_ok=False)
        self.engine = e = _MeteredEngine(state / "queue.sqlite3", base_dir=self.workspace)
        e.generate_fn = generate
        e.auto_split_enabled = False
        e.artifact_cache_enabled = arm == "B"
        e.stage_number = 0
        self.blocked = False
        with e.connect(True) as db:
            # Dedicated DB, no inherited worker pool, credentials, or project memory.
            spec = {k: worker[k] for k in ("name", "url", "model", "context_limit")}
            providers.change(db, "save", dict(spec, protocol="chat", effort=worker.get("effort", False)))
            self.worker_id, = providers.load(db)["custom"]
            providers.change(db, "select", {"worker": self.worker_id, "pool_mode": "single"})
            db.execute("CREATE TABLE exp005_events(stage INTEGER, seq INTEGER, data TEXT, PRIMARY KEY(stage,seq))")

    def _ask(self, role, prompt, context, parent=None, attempt=1):
        e = self.engine
        st = e.stage
        readonly = role in ("diagnose", "review")
        if not st.allowance(role)[0]:
            raise EvaluationError("No remaining stage budget")
        if len(context) > 36000 or len(prompt) > 12000:
            raise EvaluationError("Host must select a smaller public context")
        # Code and diagnosis cannot read or populate the review cache.
        e.artifact_cache_enabled = self.arm == "B" and role == "review"
        e.role = role
        kind = "review" if readonly else ("auto" if self.arm == "B" else "code")
        task = e.submit(dict(
            prompt=prompt, context=context, kind=kind, mode="async" if self.arm == "B" else "direct",
            project="EXP-005", parent=parent, attempt_no=attempt, preferred_worker=self.worker_id,
            strategy="debug_loop" if role == "repair" and self.arm == "B" else "direct",
            temperature=0, read_files=list(self.files), write_files=[] if readonly else list(self.files),
            no_cache=not e.artifact_cache_enabled,
        ))
        event = dict(task_id=task["id"], parent=parent, role=role, charged=0, state="queued")
        st.events.append(event)
        claimed = e.claim()
        if not claimed or claimed["id"] != task["id"] or claimed["worker"] != self.worker_id:
            raise EvaluationError("Unexpected queue state")
        e.execute(claimed)
        with e.connect() as db:
            task = get_task(db, task["id"])
        event.update(state=task["status"], hit=task["cache_hit"], route=task["reason"],
                     worker=task["worker"], selected=task["selected"])
        e.persist()
        return task

    def _judge(self, task, ok, evidence):
        if task["status"] == "review":
            self.engine.action(task["id"], "approve" if ok else "reject",
                               {"evidence": evidence.strip()[:3900] or "public check"})
        self.engine.stage.events[-1].update(accepted=ok)
        self.engine.persist()

    def _read(self, role, prompt, context, verify):
        # Re-check source integrity before approving a new OR cached answer.
        def fingerprint():
            return tuple(hashlib.sha256((self.workspace / p).read_bytes()).digest() for p in self.files)
        before = fingerprint()
        task = self._ask(role, prompt, context)
        valid = (task["status"] == "review" and bool(verify(role, task["output"]))
                 and before == fingerprint() and self.clock() < self.engine.stage.deadline)
        self._judge(task, valid, "Verified read-only finding" if valid else "Unverified read-only finding")
        return task["output"] if valid else ""

    def run_stage(self, number, requirement, *, context, evaluate, verify, review_prompt=None):
        """context() returns current public evidence. evaluate(text, allowed) is trusted host code.

        The evaluator must enforce the write list, apply atomically and return only
        public results. Raise EvaluationError on a broken sandbox, never give a
        hidden test name or hidden score to this method.
        """
        e = self.engine
        if self.blocked or number not in (1, 2) or number != e.stage_number + 1:
            raise EvaluationError("Stage order or infrastructure failure")
        self.blocked = True
        e.stage_number = number
        st = e.stage = Stage(self.arm, self.clock)
        feedback = ""
        if review_prompt:
            st.reviewed = True
            feedback = self._read("review", review_prompt, context(), verify)
        parent, root, attempt = None, None, 0
        passed = False
        while st.allowance("repair")[0]:
            attempt += 1
            prompt = requirement + "\nAllowed files: " + ", ".join(self.files)
            if feedback:
                prompt += "\nPublic observations:\n" + feedback[:3000]
            task = self._ask("repair" if parent else "draft", prompt, context(), parent, attempt)
            root = root or task["id"]
            parent = task["id"]
            if task["status"] == "review" and self.clock() < st.deadline:
                result = evaluate(task["output"], self.files)
                if not isinstance(result, PublicResult) or (result.complete and (
                        result.tests_run < 1 or not result.digest or (result.passed and result.failures))):
                    raise EvaluationError("Missing or inconsistent public results")
                if result.passed and not result.complete:
                    raise EvaluationError("Incomplete candidate cannot pass")
            elif task["status"] == "failed" or self.clock() >= st.deadline:
                result = PublicResult("", False, task["error"] or "Timed out", complete=False)
            else:
                raise EvaluationError("Unexpected task status")
            on_time = self.clock() < st.deadline
            self._judge(task, result.passed and on_time, result.feedback)
            with e.connect() as db:
                progress = solver.evaluate_progress(db, root)
            st.events[-1].update(snapshot=result.digest, attempts=progress["attempts_count"],
                                 complete=result.complete, tests_run=result.tests_run)
            e.persist()
            if not on_time or st.events[-1].get("finish") == "timeout":
                break
            action = st.observe(result)
            if action in ("done", "stop"):
                passed = action == "done"
                break
            feedback = result.feedback
            if action == "diagnose":
                note = self._read("diagnose", "只读诊断，指出重复失败的跨文件原因，不提供补丁。\n"
                                  + requirement + "\n" + feedback[:2000], context(), verify)
                if note:
                    feedback += "\nIndependent diagnosis:\n" + note
        self.blocked = False
        return dict(stage=number, arm=self.arm, public_passed=passed, first_public=bool(st.first_pass),
                    calls=st.calls, output_tokens=sum(x["charged"] for x in st.events
                                                      if x.get("finish") != "timeout"),
                    reserved_tokens=st.tokens, diagnosed=st.diagnosed, events=st.events)
