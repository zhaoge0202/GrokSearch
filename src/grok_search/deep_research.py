"""SQLite-persisted asynchronous deep research job engine and standalone CLI."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from typing import Any, Awaitable, Callable

from .config import config
from .errors import redact
from .sources import url_identity

SearchFn = Callable[..., Awaitable[dict]]


class ResearchStore:
    """Thread-safe SQLite store for deep research jobs, evidence ledgers, and section graphs."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = Path(db_path) if db_path is not None else config.research_db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_jobs (
                    job_id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    budget_s REAL NOT NULL,
                    hard_timeout_s REAL NOT NULL,
                    max_rounds INTEGER NOT NULL,
                    rounds_completed INTEGER NOT NULL DEFAULT 0,
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    sections_json TEXT NOT NULL DEFAULT '[]',
                    report TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.commit()

    def create_job(
        self,
        topic: str,
        *,
        max_rounds: int,
        budget_s: float,
        hard_timeout_s: float,
    ) -> dict:
        now = time.time()
        job_id = uuid.uuid4().hex[:12]
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO research_jobs
                (job_id, topic, status, created_at, updated_at, budget_s, hard_timeout_s, max_rounds)
                VALUES (?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (job_id, topic, now, now, float(budget_s), float(hard_timeout_s), int(max_rounds)),
            )
            conn.commit()
        return self.get_job(job_id)  # type: ignore[return-value]

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        rounds_completed: int | None = None,
        evidence: list[dict] | None = None,
        sections: list[dict] | None = None,
        report: str | None = None,
        error: str | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [time.time()]
        if status is not None:
            fields.append("status = ?")
            values.append(status)
        if rounds_completed is not None:
            fields.append("rounds_completed = ?")
            values.append(int(rounds_completed))
        if evidence is not None:
            fields.append("evidence_json = ?")
            values.append(json.dumps(evidence, ensure_ascii=False))
        if sections is not None:
            fields.append("sections_json = ?")
            values.append(json.dumps(sections, ensure_ascii=False))
        if report is not None:
            fields.append("report = ?")
            values.append(report)
        if error is not None:
            fields.append("error = ?")
            values.append(redact(error, 500))
        values.append(job_id)
        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE research_jobs SET {', '.join(fields)} WHERE job_id = ?", values)
            conn.commit()

    def get_job(self, job_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM research_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "topic": row["topic"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "budget_s": row["budget_s"],
            "hard_timeout_s": row["hard_timeout_s"],
            "max_rounds": row["max_rounds"],
            "rounds_completed": row["rounds_completed"],
            "evidence": json.loads(row["evidence_json"] or "[]"),
            "sections": json.loads(row["sections_json"] or "[]"),
            "report": row["report"],
            "error": row["error"],
        }


class DeepResearchEngine:
    """Iterative evidence-ledger deep research runner backed by SQLite state."""

    def __init__(self, store: ResearchStore | None = None):
        self.store = store or ResearchStore()
        self._tasks: dict[str, asyncio.Task] = {}

    def reset(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()

    async def start_job(
        self,
        topic: str,
        search_fn: SearchFn,
        *,
        max_rounds: int = 3,
        budget_s: float | None = None,
        hard_timeout_s: float | None = None,
        verify: bool = True,
    ) -> dict:
        clean_topic = (topic or "").strip()
        if not clean_topic:
            raise ValueError("topic must be non-empty")
        rounds = max(1, min(int(max_rounds), 6))
        soft_budget = float(budget_s if budget_s is not None else config.research_budget_s)
        hard_limit = max(soft_budget, float(hard_timeout_s if hard_timeout_s is not None else config.research_hard_timeout_s))
        job = self.store.create_job(clean_topic, max_rounds=rounds, budget_s=soft_budget, hard_timeout_s=hard_limit)
        job_id = job["job_id"]
        task = asyncio.create_task(self._run(job_id, clean_topic, search_fn, rounds, soft_budget, hard_limit, verify))
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: self._tasks.pop(jid, None))
        return job

    def get_status(self, job_id: str) -> dict | None:
        return self.store.get_job(job_id)

    def cancel_job(self, job_id: str) -> dict | None:
        job = self.store.get_job(job_id)
        if job is None:
            return None
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        if job["status"] in ("queued", "running"):
            self.store.update_job(job_id, status="cancelled")
        return self.store.get_job(job_id)

    async def _run(
        self,
        job_id: str,
        topic: str,
        search_fn: SearchFn,
        max_rounds: int,
        budget_s: float,
        hard_timeout_s: float,
        verify: bool,
    ) -> None:
        started = time.monotonic()
        self.store.update_job(job_id, status="running")
        evidence: list[dict] = []
        seen_urls: set[str] = set()
        sections: list[dict] = []

        async def _execute_rounds() -> None:
            for round_idx in range(1, max_rounds + 1):
                if time.monotonic() - started >= budget_s and round_idx > 1:
                    break
                if round_idx == 1:
                    query = topic
                    inst = "Provide a comprehensive structured overview with verifiable citations."
                else:
                    known_hosts = sorted({src.get("url", "").split("/")[2] for src in evidence if "://" in src.get("url", "")})[:5]
                    query = f"{topic} verification gaps counterevidence primary sources"
                    inst = (
                        f"Round {round_idx} deep dive. Cross-check missing edge cases, primary specifications, and conflicting claims. "
                        f"Already covered hosts: {', '.join(known_hosts) or 'none'}."
                    )
                res = await search_fn(query=query, instructions=inst, verify=verify)
                if not isinstance(res, dict):
                    continue
                content = (res.get("content") or "").strip()
                new_sources = 0
                for src in res.get("sources_list") or []:
                    url = (src.get("url") or "").strip() if isinstance(src, dict) else ""
                    if not url:
                        continue
                    key = url_identity(url)
                    if key not in seen_urls:
                        seen_urls.add(key)
                        new_sources += 1
                        evidence.append({
                            "round": round_idx,
                            "url": url,
                            "title": src.get("title") or "",
                            "provider": src.get("provider") or "grok",
                        })
                if res.get("error") and not content:
                    if round_idx == 1:
                        self.store.update_job(job_id, status="failed", error=str(res["error"]))
                        return
                    break
                sections.append({
                    "round": round_idx,
                    "query": query,
                    "summary": content,
                    "new_sources": new_sources,
                })
                self.store.update_job(
                    job_id,
                    rounds_completed=round_idx,
                    evidence=evidence,
                    sections=sections,
                )
                if round_idx > 1 and new_sources == 0:
                    break

            report_lines = [f"# Deep Research Report: {topic}\n"]
            for sec in sections:
                report_lines.append(f"## Round {sec['round']}: {sec['query']}\n")
                report_lines.append(sec["summary"])
                report_lines.append("")
            if evidence:
                report_lines.append(f"## Evidence Ledger ({len(evidence)} unique sources)")
                for i, ev in enumerate(evidence, 1):
                    title = ev["title"] or ev["url"]
                    report_lines.append(f"{i}. [{title}]({ev['url']}) _(round {ev['round']}, {ev['provider']})_")
            self.store.update_job(
                job_id,
                status="completed",
                rounds_completed=len(sections),
                evidence=evidence,
                sections=sections,
                report="\n".join(report_lines).strip(),
            )

        try:
            await asyncio.wait_for(_execute_rounds(), timeout=hard_timeout_s)
        except asyncio.CancelledError:
            self.store.update_job(
                job_id,
                status="cancelled",
                rounds_completed=len(sections),
                evidence=evidence,
                sections=sections,
            )
        except asyncio.TimeoutError:
            self.store.update_job(
                job_id,
                status="timed_out",
                rounds_completed=len(sections),
                evidence=evidence,
                sections=sections,
                error=f"Exceeded hard timeout {hard_timeout_s:.0f}s",
            )
        except Exception as e:
            self.store.update_job(
                job_id,
                status="failed",
                rounds_completed=len(sections),
                evidence=evidence,
                sections=sections,
                error=str(e),
            )


def cli_main(argv: list[str] | None = None) -> int:
    """Entrypoint for `grok-search-research <topic>` CLI."""
    import argparse
    from . import server

    parser = argparse.ArgumentParser(prog="grok-search-research", description="Run multi-round deep research with SQLite evidence tracking")
    parser.add_argument("topic", help="Research topic or question")
    parser.add_argument("--rounds", type=int, default=3, help="Max research rounds (1-6, default 3)")
    parser.add_argument("--no-verify", action="store_true", help="Disable source verification")
    parser.add_argument("--output", default="", help="Optional path to write Markdown report")
    args = parser.parse_args(argv)

    async def _run() -> dict:
        engine = DeepResearchEngine()

        async def _search(query: str, instructions: str = "", verify: bool = True) -> dict:
            res = await server.web_search(query=query, instructions=instructions, verify=verify)
            if isinstance(res, dict) and res.get("session_id"):
                cached = await server.get_sources(session_id=res["session_id"])
                res["sources_list"] = cached.get("sources") or []
            return res

        job = await engine.start_job(args.topic, _search, max_rounds=args.rounds, verify=not args.no_verify)
        task = engine._tasks.get(job["job_id"])
        if task is not None:
            await task
        return engine.get_status(job["job_id"]) or job

    final_job = asyncio.run(_run())
    if args.output and final_job.get("report"):
        Path(args.output).write_text(final_job["report"], encoding="utf-8")
    else:
        print(final_job.get("report") or json.dumps(final_job, ensure_ascii=False, indent=2))
    return 0 if final_job.get("status") == "completed" else 1
