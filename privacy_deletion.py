"""Resumable multi-store privacy deletion ledger and coordinator."""
from __future__ import annotations

import asyncio
import collections
import contextlib
from dataclasses import dataclass
import json
import logging
import time
import uuid

import aiosqlite


log = logging.getLogger(__name__)
ACTIVE = {"PENDING", "IN_PROGRESS", "RETRYABLE"}
# The pending stage of a deletion that could not wait for a write already under way: it stays queued and runs
# again by itself once that write is done.
WRITES_IN_PROGRESS = "writes_in_progress"


@dataclass(frozen=True)
class DeletionResult:
    request_id: str
    user_id: int
    status: str
    completed_stages: tuple[str, ...]
    pending_stage: str = ""
    error_category: str = ""

    @property
    def complete(self) -> bool:
        return self.status == "COMPLETE"


class PrivacyDeletionCoordinator:
    """A saga ledger: each idempotent subsystem stage is durably checkpointed."""

    def __init__(self, db_path: str, stages: dict[str, object], *, retention_days=30):
        self.db_path = db_path
        self.stages = stages
        self.retention_seconds = max(86400, retention_days * 86400)
        # A reply already being written when someone's deletion starts (a voice reply keeps generating after the
        # call cancels it) used to save their message, mood and milestones back once it finished. Each deletion
        # moves the person's epoch on; writes for a reply taken at an older epoch are refused.
        self._epochs = collections.Counter()
        self._deleting = collections.Counter()
        self._writers = collections.Counter()
        self.settle_seconds = 5.0
        # A write still under way when the deletion stopped waiting used to save after the deletion had reported
        # COMPLETE. Such a deletion deletes what is there and stays queued; once the last of those writes is done it
        # runs again (_redo: whose deletion must, _finishers: the task doing it).
        self._redo = set()
        self._finishers = {}
        # Per-person lock so deletions for the same person run one at a time; deleted when idle so a lock never
        # outlives the event loop it was created in (Python 3.9).
        self._turns = {}
        # When each person's latest deletion in this process started (time.time()). With the started_at of the
        # jobs ledger (kept retention_days) it tells what was written before their deletion: Discord still holds
        # those messages, and they must not be used again.
        self._started = {}

    def write_epoch(self, user_id: int) -> int:
        """Take this when a reply for the user starts; pass it to writes() when the reply saves anything."""
        return self._epochs[user_id]

    def deleting(self, user_id: int) -> bool:
        return self._deleting[user_id] > 0

    @contextlib.asynccontextmanager
    async def writes(self, user_id: int, epoch: int | None = None):
        """Wrap a reply's memory writes. Yields False, and nothing may be written, when a deletion of the user is
        running or started after the reply did (epoch). A deletion waits up to settle_seconds for writes already
        under way; for one still running after that it deletes, stays queued and runs again once it is done, so
        whatever is written here is deleted with the rest."""
        epoch = self._epochs[user_id] if epoch is None else epoch
        if self._deleting[user_id] or self._epochs[user_id] != epoch:
            yield False
            return
        self._writers[user_id] += 1
        try:
            yield True
        finally:
            self._writers[user_id] -= 1
            if self._writers[user_id] <= 0:
                del self._writers[user_id]
                if self._owed(user_id):
                    self._finish_later(user_id)

    def _owed(self, user_id: int) -> bool:
        """A deletion that could not wait for a write runs again once no write of theirs is under way and no deletion
        of theirs is running (one that is running runs it again itself, at its end, if it still must)."""
        return user_id in self._redo and not self._writers[user_id] and not self._deleting[user_id]

    @contextlib.asynccontextmanager
    async def _turn(self, user_id: int):
        """Serialize deletions of one person; other people run concurrently."""
        turn = self._turns.get(user_id)
        if turn is None:
            turn = [asyncio.Lock(), 0]
            self._turns[user_id] = turn
        turn[1] += 1
        try:
            async with turn[0]:
                yield
        finally:
            turn[1] -= 1
            if turn[1] <= 0 and self._turns.get(user_id) is turn:
                del self._turns[user_id]

    def _finish_later(self, user_id: int) -> None:
        if user_id not in self._finishers:  # also the task's reference, so it is not collected while it runs
            self._finishers[user_id] = asyncio.get_running_loop().create_task(self._finish(user_id))

    async def _finish(self, user_id: int) -> None:
        """Run a deletion again now that the writes it could not wait for are done."""
        try:
            if self._owed(user_id):  # still: someone may have started a deletion or a write meanwhile
                await self.run(user_id, create=False)  # alone, with nothing under way: never creates a second job
        except Exception as exc:
            log.exception("privacy deletion rerun failed", extra={
                "user_id": user_id, "error_category": type(exc).__name__,
            })
        finally:
            self._finishers.pop(user_id, None)

    async def _settle_writes(self, user_id: int) -> None:
        deadline = time.monotonic() + self.settle_seconds
        while self._writers[user_id] and time.monotonic() < deadline:
            await asyncio.sleep(0.02)

    async def _connect(self):
        db = await aiosqlite.connect(self.db_path, timeout=15)
        await db.execute("PRAGMA busy_timeout=15000")
        await db.execute("PRAGMA foreign_keys=ON")
        return db

    async def pending_count(self) -> int:
        db = await self._connect()
        try:
            exists = await (await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='privacy_deletion_jobs'"
            )).fetchone()
            if not exists:
                return False
            row = await (await db.execute(
                "SELECT COUNT(*) FROM privacy_deletion_jobs WHERE status IN ('PENDING','IN_PROGRESS','RETRYABLE')"
            )).fetchone()
            return int(row[0] or 0)
        finally:
            await db.close()

    async def is_pending(self, user_id: int) -> bool:
        """Return whether this user has an unfinished deletion saga."""
        db = await self._connect()
        try:
            exists = await (await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='privacy_deletion_jobs'"
            )).fetchone()
            if not exists:
                return False
            row = await (await db.execute(
                "SELECT 1 FROM privacy_deletion_jobs WHERE user_id=? "
                "AND status IN ('PENDING','IN_PROGRESS','RETRYABLE') LIMIT 1",
                (user_id,),
            )).fetchone()
            return bool(row)
        finally:
            await db.close()

    async def deletion_cutoff(self, user_id: int) -> float | None:
        """Anything this person wrote at or before the returned time (time.time() seconds) may no longer be used:
        when their latest deletion started, or infinity while one is running or unfinished; None when they have no
        deletion on record. Reads only; stores nothing."""
        if self._deleting[user_id]:
            return float("inf")
        started = self._started.get(user_id)
        db = await self._connect()
        try:
            exists = await (await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='privacy_deletion_jobs'"
            )).fetchone()
            if exists:
                row = await (await db.execute(
                    "SELECT MAX(created_at), "
                    "MAX(CASE WHEN status IN ('PENDING','IN_PROGRESS','RETRYABLE') THEN 1 ELSE 0 END) "
                    "FROM privacy_deletion_jobs WHERE user_id=?",
                    (user_id,),
                )).fetchone()
                if row and row[1]:
                    return float("inf")
                if row and row[0] is not None:
                    started = max(started or 0.0, float(row[0]))
        finally:
            await db.close()
        if self._deleting[user_id]:
            return float("inf")
        return started

    async def unfinished(self, request_id: str) -> bool:
        """Whether this deletion request is still unfinished (a retry button retries only its own request)."""
        db = await self._connect()
        try:
            exists = await (await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='privacy_deletion_jobs'"
            )).fetchone()
            if not exists:
                return False
            row = await (await db.execute(
                "SELECT 1 FROM privacy_deletion_jobs WHERE request_id=? "
                "AND status IN ('PENDING','IN_PROGRESS','RETRYABLE') LIMIT 1",
                (request_id,),
            )).fetchone()
            return bool(row)
        finally:
            await db.close()

    async def _load_or_create(
        self, user_id: int, retried: str | None = None, *, create: bool = True,
    ) -> tuple[str, dict] | None:
        db = await self._connect()
        try:
            await db.execute("BEGIN IMMEDIATE")
            if retried is not None:
                row = await (await db.execute(
                    "SELECT request_id,stages_json FROM privacy_deletion_jobs "
                    "WHERE request_id=? AND user_id=? AND status IN ('PENDING','IN_PROGRESS','RETRYABLE') "
                    "LIMIT 1", (retried, user_id),
                )).fetchone()
            else:
                row = await (await db.execute(
                    "SELECT request_id,stages_json FROM privacy_deletion_jobs "
                    "WHERE user_id=? AND status IN ('PENDING','IN_PROGRESS','RETRYABLE') "
                    "ORDER BY created_at DESC LIMIT 1", (user_id,),
                )).fetchone()
            now = time.time()
            if row:
                request_id, stages = row[0], json.loads(row[1] or "{}")
            elif retried is not None or not create:
                await db.rollback()
                return None
            else:
                request_id, stages = uuid.uuid4().hex, {}
                await db.execute(
                    "INSERT INTO privacy_deletion_jobs VALUES(?,?,?,?,?,?,?,?,?)",
                    (request_id, user_id, "PENDING", "{}", now, now, 0, None, None),
                )
            await db.execute(
                "UPDATE privacy_deletion_jobs SET status='IN_PROGRESS',updated_at=?,"
                "last_error_category=NULL,last_error_stage=NULL WHERE request_id=?",
                (now, request_id),
            )
            await db.commit()
            return request_id, stages
        except asyncio.CancelledError:
            await db.rollback()
            raise
        except (aiosqlite.OperationalError, aiosqlite.IntegrityError):
            await db.rollback()
            raise
        finally:
            await db.close()

    async def _checkpoint(self, request_id, stages, *, status, error="", stage=""):
        db = await self._connect()
        try:
            now = time.time()
            await db.execute(
                "UPDATE privacy_deletion_jobs SET status=?,stages_json=?,updated_at=?,"
                "completed_at=?,last_error_category=?,last_error_stage=? WHERE request_id=?",
                (status, json.dumps(stages, separators=(",", ":")), now,
                 now if status == "COMPLETE" else 0, error or None, stage or None,
                 request_id),
            )
            await db.commit()
        finally:
            await db.close()

    async def _delete(
        self, user_id: int, retried: str | None = None, *, create: bool = True,
    ) -> DeletionResult | None:
        await self._settle_writes(user_id)
        # A write admitted before this deletion and still running could save after it: delete now anyway, but
        # leave the deletion queued until that write is done and every stage has run again.
        unfinished = bool(self._writers[user_id])
        was_redo = user_id in self._redo
        if unfinished:
            self._redo.add(user_id)
        else:
            # Under _turn(user_id), with no write under way (none can start now): this run deletes all there is, so
            # nothing is owed after it, also if a stage fails (that stays queued for a retry, as any deletion does).
            self._redo.discard(user_id)
        result = await self._run(user_id, final=not unfinished, retried=retried, create=create)
        if result is None and unfinished and not was_redo:
            self._redo.discard(user_id)
        return result

    async def run(self, user_id: int, *, create: bool = True) -> DeletionResult | None:
        self._epochs[user_id] += 1
        self._deleting[user_id] += 1
        self._started[user_id] = time.time()
        try:
            async with self._turn(user_id):
                return await self._delete(user_id, create=create)
        finally:
            self._deleting[user_id] -= 1
            if self._deleting[user_id] <= 0:
                del self._deleting[user_id]
            if self._owed(user_id):
                self._finish_later(user_id)  # the writes it could not wait for ended while it ran

    async def retry(self, user_id: int, request_id: str) -> DeletionResult | None:
        """Retry only this unfinished deletion request; never create a job or bump the epoch if it finished."""
        if not await self.unfinished(request_id):
            return None
        async with self._turn(user_id):
            if not await self.unfinished(request_id):
                return None
            self._epochs[user_id] += 1
            self._deleting[user_id] += 1
            self._started[user_id] = time.time()
            try:
                return await self._delete(user_id, retried=request_id)
            finally:
                self._deleting[user_id] -= 1
                if self._deleting[user_id] <= 0:
                    del self._deleting[user_id]
                if self._owed(user_id):
                    self._finish_later(user_id)

    async def _run(
        self, user_id: int, *, final: bool = True, retried: str | None = None, create: bool = True,
    ) -> DeletionResult | None:
        loaded = await self._load_or_create(user_id, retried=retried, create=create)
        if loaded is None:
            return None
        request_id, completed = loaded
        if not final:
            completed = {}  # every stage runs now, for whatever is there already
        # Not final: a write still under way may save into any stage's tables, so no stage is recorded as done
        # until the deletion runs again after it.
        recorded = completed if final else {}
        for stage_name, operation in self.stages.items():
            if completed.get(stage_name) == "COMPLETE":
                continue
            try:
                await operation(user_id)
            except asyncio.CancelledError:
                await self._checkpoint(
                    request_id, recorded, status="RETRYABLE",
                    error="cancelled", stage=stage_name,
                )
                raise
            except (aiosqlite.OperationalError, aiosqlite.IntegrityError) as exc:
                category = "sqlite_" + type(exc).__name__.replace("Error", "").lower()
                await self._checkpoint(
                    request_id, recorded, status="RETRYABLE",
                    error=category, stage=stage_name,
                )
                log.error("privacy deletion stage failed", extra={
                    "request_id": request_id, "user_id": user_id,
                    "subsystem": stage_name, "error_category": category,
                }, exc_info=exc)
                return DeletionResult(
                    request_id, user_id, "RETRYABLE", tuple(completed),
                    stage_name, category,
                )
            except Exception as exc:
                category = type(exc).__name__
                await self._checkpoint(
                    request_id, recorded, status="RETRYABLE",
                    error=category, stage=stage_name,
                )
                log.exception("privacy deletion stage failed", extra={
                    "request_id": request_id, "user_id": user_id,
                    "subsystem": stage_name, "error_category": category,
                }, exc_info=exc)
                return DeletionResult(
                    request_id, user_id, "RETRYABLE", tuple(completed),
                    stage_name, category,
                )
            completed[stage_name] = "COMPLETE"
            await self._checkpoint(request_id, recorded, status="IN_PROGRESS")
        if not final:
            await self._checkpoint(request_id, {}, status="RETRYABLE", error=WRITES_IN_PROGRESS,
                                   stage=WRITES_IN_PROGRESS)
            return DeletionResult(request_id, user_id, "RETRYABLE", tuple(completed), WRITES_IN_PROGRESS,
                                  WRITES_IN_PROGRESS)
        await self._checkpoint(request_id, completed, status="COMPLETE")
        await self.prune()
        return DeletionResult(request_id, user_id, "COMPLETE", tuple(completed))

    async def prune(self) -> int:
        db = await self._connect()
        try:
            cursor = await db.execute(
                "DELETE FROM privacy_deletion_jobs WHERE status='COMPLETE' AND completed_at<?",
                (time.time() - self.retention_seconds,),
            )
            await db.commit()
            return max(0, cursor.rowcount)
        finally:
            await db.close()
