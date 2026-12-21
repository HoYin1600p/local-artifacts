"""SQLite WAL repository mixin for artifact media metadata, quotas, reservations, and GC."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import aiosqlite

from local_artifacts.core.clock import Clock
from local_artifacts.core.constants import (
    DEFAULT_RESERVATION_TTL_SEC,
    MEDIA_TMP_GRACE_SEC,
    ErrorCode,
)
from local_artifacts.core.contracts import MediaPruneStats, MediaRow, StagedMediaFile
from local_artifacts.core.errors import LocalArtifactsError
from local_artifacts.core.models import (
    ArtifactMediaListResponse,
    ArtifactMediaRecord,
    ChangeLogEntry,
    ReserveArtifactResponse,
)
from local_artifacts.core.protocol import SSE_MEDIA_CHANGED
from local_artifacts.core.security import MEDIA_ID_RE, generate_id, sha256_hex
from local_artifacts.server.db.connection import _cancel_safe_rollback
from local_artifacts.server.media_store import (
    MediaLifecycleCoordinator,
    _fsync_dir_best_effort,
    _validate_artifact_id_segment,
    _wait_task_settled,
)

logger = logging.getLogger(__name__)

_SQLITE_IN_BATCH_SIZE = 400


class MediaRepoMixin:
    """Implements MediaRepository protocol with coordinator-guarded lifecycle and quotas."""

    clock: Clock
    media_dir: Path
    coordinator: MediaLifecycleCoordinator
    _gc_resume_after: str | None = None
    _insert_change: Any
    _emit_entries: Any

    def _row_to_media_row(self, row: aiosqlite.Row) -> MediaRow:
        return MediaRow(
            media_id=str(row["media_id"]),
            artifact_id=str(row["artifact_id"]),
            filename=str(row["filename"]),
            mime_type=str(row["mime_type"]),
            ext=str(row["ext"]),
            size_bytes=int(row["size_bytes"]),
            sha256=str(row["sha256"]),
            width=int(row["width"]) if row["width"] is not None else None,
            height=int(row["height"]) if row["height"] is not None else None,
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            created_at_ms=int(row["created_at_ms"]),
        )

    def _safe_media_file_path(self, artifact_id: str, media_id: str, ext: str) -> Path:
        clean_art = _validate_artifact_id_segment(artifact_id)
        root = self.media_dir.resolve()
        candidate = (root / clean_art / f"{media_id}.{ext}").resolve()
        if not candidate.is_relative_to(root):
            raise LocalArtifactsError(ErrorCode.INVALID_REQUEST, "Media path escapes storage root.")
        return candidate

    async def _check_media_committed_shielded(self, media_id: str) -> bool:
        """Re-query via reader connection to check whether a media row committed."""
        task = asyncio.create_task(
            self._read_fetchone("SELECT 1 FROM artifact_media WHERE media_id = ?", (media_id,))
        )
        res, exc, cancelled = await _wait_task_settled(task)
        if task.cancelled() or cancelled is not None:
            raise RuntimeError("Commit verification cancelled")
        if exc is not None:
            raise exc
        return res is not None

    async def reserve_artifact_id(
        self,
        *,
        owner_client_id: str,
        actor: str,
        ttl_sec: int = DEFAULT_RESERVATION_TTL_SEC,
    ) -> ReserveArtifactResponse:
        effective_ttl = max(60, int(ttl_sec))
        artifact_id = generate_id("art")
        async with self._transaction() as conn:
            now_ms = self.clock.now_ms()
            expires_at_ms = now_ms + effective_ttl * 1000
            await conn.execute(
                """
                INSERT INTO artifact_reservations (
                    artifact_id, owner_client_id, actor, created_at_ms, expires_at_ms
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (artifact_id, owner_client_id.strip(), actor, now_ms, expires_at_ms),
            )
        return ReserveArtifactResponse(artifact_id=artifact_id, expires_at_ms=expires_at_ms)

    async def delete_reservation(
        self,
        artifact_id: str,
        *,
        scoped_client_id: str | None = None,
    ) -> bool:
        async with self.coordinator.lock():
            deleted = False
            async with self._transaction() as conn:
                cur = await conn.execute(
                    "SELECT owner_client_id FROM artifact_reservations WHERE artifact_id = ?",
                    (artifact_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    return False
                if scoped_client_id is not None and str(row["owner_client_id"] or "") != scoped_client_id:
                    raise LocalArtifactsError(
                        ErrorCode.FORBIDDEN_USER,
                        "Client-scoped agent token is not permitted to delete another client's reservation.",
                    )
                await conn.execute(
                    "DELETE FROM artifact_media WHERE artifact_id = ?",
                    (artifact_id,),
                )
                await conn.execute(
                    "DELETE FROM artifact_reservations WHERE artifact_id = ?",
                    (artifact_id,),
                )
                deleted = True
            if deleted:
                await self.coordinator.remove_artifact_dir_safe(artifact_id)
            return deleted

    async def check_media_target_owner(self, artifact_id: str) -> str:
        row = await self._read_fetchone(
            "SELECT origin_client_id FROM artifacts WHERE artifact_id = ?",
            (artifact_id,),
        )
        if row is not None:
            return str(row["origin_client_id"] or "")
        res_row = await self._read_fetchone(
            "SELECT owner_client_id, expires_at_ms FROM artifact_reservations WHERE artifact_id = ?",
            (artifact_id,),
        )
        if res_row is not None and int(res_row["expires_at_ms"]) > self.clock.now_ms():
            return str(res_row["owner_client_id"] or "")
        raise LocalArtifactsError(
            ErrorCode.ARTIFACT_NOT_FOUND,
            f"Artifact {artifact_id!r} not found.",
        )

    async def get_media_quota_usage(self, artifact_id: str) -> tuple[int, int, int]:
        """Return ``(artifact_bytes, artifact_count, total_bytes)``."""
        art_row = await self._read_fetchone(
            """
            SELECT COALESCE(SUM(size_bytes), 0) AS bytes, COUNT(*) AS cnt
            FROM artifact_media
            WHERE artifact_id = ?
            """,
            (artifact_id,),
        )
        tot_row = await self._read_fetchone(
            "SELECT COALESCE(SUM(size_bytes), 0) AS bytes FROM artifact_media"
        )
        art_bytes = int(art_row["bytes"]) if art_row is not None else 0
        art_count = int(art_row["cnt"]) if art_row is not None else 0
        tot_bytes = int(tot_row["bytes"]) if tot_row is not None else 0
        return art_bytes, art_count, tot_bytes

    async def _resolve_media_owner_in_tx(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str,
        scoped_client_id: str | None,
        now_ms: int,
    ) -> bool:
        """Verify ownership inside a write transaction; return True if published."""
        cur_a = await conn.execute(
            "SELECT origin_client_id FROM artifacts WHERE artifact_id = ?",
            (artifact_id,),
        )
        art_row = await cur_a.fetchone()
        if art_row is not None:
            is_published = True
            owner_client_id = str(art_row["origin_client_id"] or "")
        else:
            cur_r = await conn.execute(
                """
                SELECT owner_client_id, expires_at_ms
                FROM artifact_reservations
                WHERE artifact_id = ?
                """,
                (artifact_id,),
            )
            res_row = await cur_r.fetchone()
            if res_row is None or int(res_row["expires_at_ms"]) <= now_ms:
                raise LocalArtifactsError(
                    ErrorCode.ARTIFACT_NOT_FOUND,
                    f"Artifact {artifact_id!r} not found.",
                )
            is_published = False
            owner_client_id = str(res_row["owner_client_id"] or "")

        if scoped_client_id is not None and owner_client_id != scoped_client_id:
            raise LocalArtifactsError(
                ErrorCode.FORBIDDEN_USER,
                "Client-scoped agent token is not permitted to upload media to another client's artifact.",
            )
        return is_published

    async def _check_media_quotas_in_tx(
        self,
        conn: aiosqlite.Connection,
        artifact_id: str,
        size_bytes: int,
        limits: tuple[int, int, int],
    ) -> None:
        """Enforce ``(max_artifact_bytes, max_artifact_count, max_total_bytes)`` inside a tx."""
        max_artifact_bytes, max_artifact_count, max_total_bytes = limits
        cur_q_art = await conn.execute(
            """
            SELECT COALESCE(SUM(size_bytes), 0) AS bytes, COUNT(*) AS cnt
            FROM artifact_media
            WHERE artifact_id = ?
            """,
            (artifact_id,),
        )
        q_art = await cur_q_art.fetchone()
        art_bytes = int(q_art["bytes"])
        art_count = int(q_art["cnt"])

        cur_q_tot = await conn.execute(
            "SELECT COALESCE(SUM(size_bytes), 0) AS bytes FROM artifact_media"
        )
        q_tot = await cur_q_tot.fetchone()
        tot_bytes = int(q_tot["bytes"])

        if art_count + 1 > max_artifact_count:
            raise LocalArtifactsError(
                ErrorCode.MEDIA_QUOTA_EXCEEDED,
                f"Artifact media count limit exceeded ({art_count + 1} > {max_artifact_count}).",
            )
        if art_bytes + size_bytes > max_artifact_bytes:
            raise LocalArtifactsError(
                ErrorCode.MEDIA_QUOTA_EXCEEDED,
                f"Artifact media byte quota exceeded ({art_bytes + size_bytes} > {max_artifact_bytes}).",
            )
        if tot_bytes + size_bytes > max_total_bytes:
            raise LocalArtifactsError(
                ErrorCode.MEDIA_QUOTA_EXCEEDED,
                f"Global media byte quota exceeded ({tot_bytes + size_bytes} > {max_total_bytes}).",
            )

    async def _record_media_change_in_tx(
        self,
        conn: aiosqlite.Connection,
        *,
        artifact_id: str,
        is_published: bool,
        action: str,
        media_id: str,
        now_ms: int,
    ) -> ChangeLogEntry | None:
        if not is_published:
            return None
        return await self._insert_change(
            conn,
            artifact_id,
            SSE_MEDIA_CHANGED,
            {"artifact_id": artifact_id, "action": action, "media_id": media_id},
            now_ms,
        )

    async def insert_artifact_media(
        self,
        staged: StagedMediaFile,
        *,
        public_base_url: str,
        actor: str,
        scoped_client_id: str | None,
        max_artifact_bytes: int,
        max_artifact_count: int,
        max_total_bytes: int,
        idempotency_key: str | None = None,
    ) -> tuple[ArtifactMediaRecord, bool]:
        _ = actor
        op = f"media_upload:{scoped_client_id or 'global'}:{staged.artifact_id}"
        req_hash = sha256_hex(f"{staged.sha256}:{staged.filename}:{staged.mime_type}")
        replaced = False
        committed = False
        commit_uncertain = False
        replay_record: ArtifactMediaRecord | None = None
        change_entry: ChangeLogEntry | None = None

        async with self.coordinator.lock():
            try:
                conn = self._require_writer()
                async with self._write_lock:
                    if conn.in_transaction:
                        await _cancel_safe_rollback(conn)
                    begun = False
                    try:
                        await conn.execute("BEGIN IMMEDIATE")
                        begun = True
                        now_ms = self.clock.now_ms()
                        cached = await self._check_idempotency(
                            conn, op, idempotency_key, req_hash, now_ms
                        )
                        if cached is not None:
                            await _cancel_safe_rollback(conn)
                            begun = False
                            replay_record = ArtifactMediaRecord(**cached)
                        else:
                            is_published = await self._resolve_media_owner_in_tx(
                                conn,
                                staged.artifact_id,
                                scoped_client_id,
                                now_ms,
                            )
                            await self._check_media_quotas_in_tx(
                                conn,
                                staged.artifact_id,
                                staged.size_bytes,
                                (max_artifact_bytes, max_artifact_count, max_total_bytes),
                            )

                            # Rename already-flushed/fsynced/closed .tmp file to final path (cancel-safe).
                            replace_task = asyncio.create_task(
                                asyncio.to_thread(os.replace, staged.tmp_path, staged.final_path)
                            )
                            _rep_res, rep_exc, rep_cancelled = await _wait_task_settled(replace_task)
                            if rep_exc is None and not replace_task.cancelled():
                                replaced = True
                                if rep_cancelled is not None:
                                    raise rep_cancelled
                            else:
                                if rep_exc is not None:
                                    raise rep_exc
                                raise rep_cancelled or asyncio.CancelledError()
                            await asyncio.to_thread(_fsync_dir_best_effort, staged.final_path.parent)

                            await conn.execute(
                                """
                                INSERT INTO artifact_media (
                                    media_id, artifact_id, filename, mime_type, ext,
                                    size_bytes, sha256, width, height, duration_ms, created_at_ms
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    staged.media_id,
                                    staged.artifact_id,
                                    staged.filename,
                                    staged.mime_type,
                                    staged.ext,
                                    staged.size_bytes,
                                    staged.sha256,
                                    staged.width,
                                    staged.height,
                                    staged.duration_ms,
                                    now_ms,
                                ),
                            )
                            media_row = MediaRow(
                                media_id=staged.media_id,
                                artifact_id=staged.artifact_id,
                                filename=staged.filename,
                                mime_type=staged.mime_type,
                                ext=staged.ext,
                                size_bytes=staged.size_bytes,
                                sha256=staged.sha256,
                                width=staged.width,
                                height=staged.height,
                                duration_ms=staged.duration_ms,
                                created_at_ms=now_ms,
                            )
                            record = media_row.to_record(public_base_url)
                            await self._store_idempotency(
                                conn,
                                op,
                                idempotency_key,
                                req_hash,
                                record.model_dump(mode="json"),
                                now_ms,
                            )
                            change_entry = await self._record_media_change_in_tx(
                                conn,
                                artifact_id=staged.artifact_id,
                                is_published=is_published,
                                action="uploaded",
                                media_id=staged.media_id,
                                now_ms=now_ms,
                            )

                            # P0 #2: Cancellation-safe COMMIT — wait for worker task to settle so we know
                            # whether the commit landed before ever attempting filesystem compensation.
                            commit_task = asyncio.create_task(conn.execute("COMMIT"))
                            _commit_res, commit_exc, commit_cancelled = await _wait_task_settled(
                                commit_task
                            )
                            commit_succeeded = commit_exc is None and not commit_task.cancelled()
                            if commit_succeeded:
                                begun = False
                                committed = True
                                if change_entry is not None:
                                    self._emit_entries([change_entry])
                                if commit_cancelled is not None:
                                    # CancelledError hit our await, NOT the SQLite COMMIT task itself,
                                    # which finished cleanly! Do NOT unlink final_path.
                                    raise commit_cancelled
                            else:
                                commit_uncertain = True
                                if conn.in_transaction:
                                    await _cancel_safe_rollback(conn)
                                begun = False
                                if commit_exc is not None:
                                    raise commit_exc
                                raise commit_cancelled or asyncio.CancelledError()
                    except BaseException:
                        if begun or conn.in_transaction:
                            await _cancel_safe_rollback(conn)
                        raise
                if replay_record is not None:
                    await self.coordinator.remove_file_safe(staged.tmp_path)
                    return replay_record, True
            except BaseException:
                if not committed:
                    if not replaced:
                        await self.coordinator.remove_file_safe(staged.tmp_path)
                    elif commit_uncertain:
                        # Favor recoverable orphan over missing committed media.
                        verified_committed = False
                        try:
                            is_committed = await self._check_media_committed_shielded(staged.media_id)
                            verified_committed = is_committed
                        except BaseException:  # noqa: BLE001 - P0 #2: retain file when outcome is uncertain
                            logger.warning(
                                "Media commit outcome uncertain for %s; retaining %s for GC reconciliation.",
                                staged.media_id,
                                staged.final_path,
                            )
                            is_committed = True
                        if verified_committed and change_entry is not None:
                            self._emit_entries([change_entry])
                        if not is_committed:
                            await self.coordinator.remove_file_safe(staged.final_path)
                    else:
                        await self.coordinator.remove_file_safe(staged.final_path)
                raise

        return record, False

    async def list_artifact_media(
        self,
        artifact_id: str,
        *,
        public_base_url: str,
    ) -> ArtifactMediaListResponse:
        rows = await self._read_fetchall(
            """
            SELECT media_id, artifact_id, filename, mime_type, ext,
                   size_bytes, sha256, width, height, duration_ms, created_at_ms
            FROM artifact_media
            WHERE artifact_id = ?
            ORDER BY created_at_ms ASC, media_id ASC
            """,
            (artifact_id,),
        )
        items = [self._row_to_media_row(r).to_record(public_base_url) for r in rows]
        total_bytes = sum(item.size_bytes for item in items)
        return ArtifactMediaListResponse(
            artifact_id=artifact_id,
            total_bytes=total_bytes,
            items=items,
        )

    async def get_artifact_media_row(
        self,
        artifact_id: str,
        media_id: str,
    ) -> MediaRow | None:
        row = await self._read_fetchone(
            """
            SELECT media_id, artifact_id, filename, mime_type, ext,
                   size_bytes, sha256, width, height, duration_ms, created_at_ms
            FROM artifact_media
            WHERE artifact_id = ? AND media_id = ?
            """,
            (artifact_id, media_id),
        )
        if row is None:
            return None
        return self._row_to_media_row(row)

    async def delete_artifact_media_with_replay(
        self,
        artifact_id: str,
        media_id: str,
        *,
        actor: str,
        scoped_client_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> bool:
        _ = actor
        op = f"media_delete:{scoped_client_id or 'global'}:{artifact_id}"
        req_hash = sha256_hex(f"{artifact_id}:{media_id}")

        async with self.coordinator.lock():
            ext: str | None = None
            change_entry: ChangeLogEntry | None = None
            async with self._transaction() as conn:
                now_ms = self.clock.now_ms()
                cached = await self._check_idempotency(
                    conn, op, idempotency_key, req_hash, now_ms
                )
                if cached is not None:
                    return True

                cur_a = await conn.execute(
                    "SELECT origin_client_id FROM artifacts WHERE artifact_id = ?",
                    (artifact_id,),
                )
                art_row = await cur_a.fetchone()
                is_published = art_row is not None
                if art_row is not None:
                    owner_client_id = str(art_row["origin_client_id"] or "")
                else:
                    cur_r = await conn.execute(
                        "SELECT owner_client_id FROM artifact_reservations WHERE artifact_id = ?",
                        (artifact_id,),
                    )
                    res_row = await cur_r.fetchone()
                    if res_row is None:
                        raise LocalArtifactsError(
                            ErrorCode.ARTIFACT_NOT_FOUND,
                            f"Artifact {artifact_id!r} not found.",
                        )
                    owner_client_id = str(res_row["owner_client_id"] or "")

                if scoped_client_id is not None and owner_client_id != scoped_client_id:
                    raise LocalArtifactsError(
                        ErrorCode.FORBIDDEN_USER,
                        "Client-scoped agent token is not permitted to delete media on another client's artifact.",
                    )

                cur_m = await conn.execute(
                    "SELECT ext FROM artifact_media WHERE artifact_id = ? AND media_id = ?",
                    (artifact_id, media_id),
                )
                mrow = await cur_m.fetchone()
                if mrow is None:
                    raise LocalArtifactsError(
                        ErrorCode.MEDIA_NOT_FOUND,
                        f"Media {media_id!r} not found for artifact {artifact_id!r}.",
                    )
                ext = str(mrow["ext"])
                await conn.execute(
                    "DELETE FROM artifact_media WHERE artifact_id = ? AND media_id = ?",
                    (artifact_id, media_id),
                )
                await self._store_idempotency(
                    conn,
                    op,
                    idempotency_key,
                    req_hash,
                    {"ok": True, "artifact_id": artifact_id, "media_id": media_id, "deleted": True},
                    now_ms,
                )
                change_entry = await self._record_media_change_in_tx(
                    conn,
                    artifact_id=artifact_id,
                    is_published=is_published,
                    action="deleted",
                    media_id=media_id,
                    now_ms=now_ms,
                )

            if change_entry is not None:
                self._emit_entries([change_entry])
            if ext is not None:
                target = self._safe_media_file_path(artifact_id, media_id, ext)
                await self.coordinator.remove_file_safe(target)
                await self.coordinator.rmdir_if_empty_safe(target.parent)
            return False

    async def _batch_existing_owners(self, artifact_ids: set[str], now_ms: int) -> set[str]:
        if not artifact_ids:
            return set()
        valid: set[str] = set()
        sorted_ids = sorted(artifact_ids)
        for i in range(0, len(sorted_ids), _SQLITE_IN_BATCH_SIZE):
            batch = sorted_ids[i : i + _SQLITE_IN_BATCH_SIZE]
            rows_a = await self._read_fetchall(
                "SELECT artifact_id FROM artifacts WHERE artifact_id IN (SELECT value FROM json_each(?))",
                (json.dumps(batch),),
            )
            valid.update(str(r["artifact_id"]) for r in rows_a)
            remaining = [aid for aid in batch if aid not in valid]
            if remaining:
                rows_r = await self._read_fetchall(
                    "SELECT artifact_id FROM artifact_reservations "
                    "WHERE artifact_id IN (SELECT value FROM json_each(?)) AND expires_at_ms > ?",
                    (json.dumps(remaining), now_ms),
                )
                valid.update(str(r["artifact_id"]) for r in rows_r)
        return valid

    async def _batch_existing_media(self, media_ids: set[str]) -> dict[str, tuple[str, str]]:
        """Return mapping ``media_id -> (artifact_id, ext)`` for existing DB rows."""
        if not media_ids:
            return {}
        existing: dict[str, tuple[str, str]] = {}
        sorted_ids = sorted(media_ids)
        for i in range(0, len(sorted_ids), _SQLITE_IN_BATCH_SIZE):
            batch = sorted_ids[i : i + _SQLITE_IN_BATCH_SIZE]
            rows = await self._read_fetchall(
                "SELECT media_id, artifact_id, ext FROM artifact_media "
                "WHERE media_id IN (SELECT value FROM json_each(?))",
                (json.dumps(batch),),
            )
            for r in rows:
                existing[str(r["media_id"])] = (str(r["artifact_id"]), str(r["ext"]))
        return existing

    def _scan_media_dir_sync(
        self,
        batch_limit: int,
        resume_after: str | None = None,
    ) -> tuple[
        list[tuple[str, Path]],
        list[tuple[Path, float]],
        list[tuple[str, str, str, Path]],
        list[Path],
        str | None,
    ]:
        """Enumerate media_dir off the event loop in sorted order with resume cursor."""
        dirs: list[tuple[str, Path]] = []
        tmp_files: list[tuple[Path, float]] = []
        media_files: list[tuple[str, str, str, Path]] = []
        empty_dirs: list[Path] = []
        seen = 0
        next_cursor: str | None = None

        if not self.media_dir.exists():
            return dirs, tmp_files, media_files, empty_dirs, None

        top_dirs: list[tuple[str, Path]] = []
        with os.scandir(self.media_dir) as top_it:
            for art_entry in top_it:
                try:
                    if art_entry.is_dir(follow_symlinks=False):
                        top_dirs.append((art_entry.name, Path(art_entry.path)))
                except OSError:
                    continue
        top_dirs.sort(key=lambda item: item[0])

        if resume_after is not None:
            pending_dirs = [(name, path) for name, path in top_dirs if name > resume_after]
            if not pending_dirs:
                pending_dirs = top_dirs
        else:
            pending_dirs = top_dirs

        for art_id, art_path in pending_dirs:
            if seen >= batch_limit:
                # Hit batch limit before exhausting remaining dirs; resume after last scanned dir.
                next_cursor = dirs[-1][0] if dirs else None
                break
            dirs.append((art_id, art_path))
            seen += 1

            child_count = 0
            try:
                with os.scandir(art_path) as child_it:
                    for child in child_it:
                        child_count += 1
                        if seen >= batch_limit:
                            next_cursor = dirs[-2][0] if len(dirs) > 1 else art_id
                            break
                        try:
                            if child.is_dir(follow_symlinks=False):
                                continue
                            st = child.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        child_path = Path(child.path)
                        name = child.name
                        if name.endswith(".tmp"):
                            tmp_files.append((child_path, st.st_mtime))
                            seen += 1
                        elif "." in name:
                            stem, ext = name.rsplit(".", 1)
                            if MEDIA_ID_RE.fullmatch(stem):
                                media_files.append((art_id, stem, ext.lower(), child_path))
                                seen += 1
                        else:
                            # Unexpected stray file inside artifact dir
                            media_files.append((art_id, name, "", child_path))
                            seen += 1
            except OSError:
                continue
            if child_count == 0:
                empty_dirs.append(art_path)
            if next_cursor is not None:
                break
        return dirs, tmp_files, media_files, empty_dirs, next_cursor

    async def _prune_expired_reservations(self, now_ms: int) -> int:
        async with self._transaction() as conn:
            await conn.execute(
                """
                DELETE FROM artifact_media
                WHERE artifact_id IN (
                    SELECT artifact_id FROM artifact_reservations WHERE expires_at_ms <= ?
                )
                AND NOT EXISTS (
                    SELECT 1 FROM artifacts WHERE artifacts.artifact_id = artifact_media.artifact_id
                )
                """,
                (now_ms,),
            )
            cur = await conn.execute(
                "DELETE FROM artifact_reservations WHERE expires_at_ms <= ?",
                (now_ms,),
            )
            return int(cur.rowcount or 0)

    def _collect_prune_candidates(
        self,
        dirs: list[tuple[str, Path]],
        tmp_files: list[tuple[Path, float]],
        media_files: list[tuple[str, str, str, Path]],
        valid_owners: set[str],
        valid_media: dict[str, tuple[str, str]],
        tmp_grace_sec: int,
    ) -> tuple[list[Path], list[tuple[str, str, str, Path]], list[tuple[str, Path]]]:
        cutoff_sec = time.time() - tmp_grace_sec
        cand_tmps: list[Path] = []
        for path, mtime in tmp_files:
            if self.coordinator.is_active_staging(path):
                continue
            if tmp_grace_sec <= 0 or mtime <= cutoff_sec:
                cand_tmps.append(path)

        cand_files: list[tuple[str, str, str, Path]] = []
        for aid, mid, ext, path in media_files:
            if aid not in valid_owners:
                continue  # Handled via orphan directory removal
            db_entry = valid_media.get(mid)
            if db_entry is None or db_entry != (aid, ext):
                cand_files.append((aid, mid, ext, path))

        cand_orphan_dirs: list[tuple[str, Path]] = [
            (aid, path) for aid, path in dirs if aid not in valid_owners
        ]
        return cand_tmps, cand_files, cand_orphan_dirs

    async def _remove_stale_tmps(
        self,
        cand_tmps: list[Path],
        tmp_grace_sec: int,
        fresh_cutoff_sec: float,
    ) -> int:
        removed = 0
        for path in cand_tmps:
            if self.coordinator.is_active_staging(path):
                continue
            try:
                st = await asyncio.to_thread(path.stat)
            except OSError:
                continue
            if (
                tmp_grace_sec <= 0 or st.st_mtime <= fresh_cutoff_sec
            ) and await self.coordinator.remove_file_safe(path):
                removed += 1
        return removed

    async def _remove_orphan_files(
        self,
        cand_files: list[tuple[str, str, str, Path]],
        fresh_owners: set[str],
        fresh_media: dict[str, tuple[str, str]],
    ) -> int:
        removed = 0
        for aid, mid, ext, path in cand_files:
            if self.coordinator.is_active_staging(path):
                continue
            if aid not in fresh_owners:
                continue
            if fresh_media.get(mid) == (aid, ext):
                continue
            if await self.coordinator.remove_file_safe(path):
                removed += 1
        return removed

    async def _remove_orphan_dirs(
        self,
        cand_orphan_dirs: list[tuple[str, Path]],
        fresh_owners: set[str],
    ) -> int:
        removed = 0
        for aid, path in cand_orphan_dirs:
            if aid in fresh_owners:
                continue
            # Never remove a directory containing an active staging upload.
            if self.coordinator.has_active_staging_under(path):
                continue
            if await self.coordinator.remove_artifact_dir_safe(aid):
                removed += 1
        return removed

    async def _remove_empty_dirs(
        self,
        empty_dirs: list[Path],
        orphan_dir_names: set[str],
    ) -> int:
        removed = 0
        for path in empty_dirs:
            if path.name in orphan_dir_names:
                continue
            if self.coordinator.has_active_staging_under(path):
                continue
            if await self.coordinator.rmdir_if_empty_safe(path):
                removed += 1
        return removed

    async def _apply_prune_candidates(
        self,
        cand_tmps: list[Path],
        cand_files: list[tuple[str, str, str, Path]],
        cand_orphan_dirs: list[tuple[str, Path]],
        empty_dirs: list[Path],
        tmp_grace_sec: int,
    ) -> tuple[int, int, int]:
        # Recheck all destructive candidates under coordinator.lock() with a fresh DB snapshot (P0 #1).
        async with self.coordinator.lock():
            fresh_now_ms = self.clock.now_ms()
            fresh_cutoff_sec = time.time() - tmp_grace_sec
            recheck_art_ids = {aid for aid, _p in cand_orphan_dirs} | {
                aid for aid, _mid, _ext, _p in cand_files
            }
            recheck_media_ids = {
                mid for _aid, mid, _ext, _p in cand_files if MEDIA_ID_RE.fullmatch(mid)
            }
            fresh_owners = await self._batch_existing_owners(recheck_art_ids, fresh_now_ms)
            fresh_media = await self._batch_existing_media(recheck_media_ids)

            tmp_removed = await self._remove_stale_tmps(cand_tmps, tmp_grace_sec, fresh_cutoff_sec)
            orphan_files_removed = await self._remove_orphan_files(
                cand_files, fresh_owners, fresh_media
            )
            orphan_dirs_removed = await self._remove_orphan_dirs(cand_orphan_dirs, fresh_owners)
            orphan_dir_names = {aid for aid, _p in cand_orphan_dirs}
            orphan_dirs_removed += await self._remove_empty_dirs(empty_dirs, orphan_dir_names)
            return tmp_removed, orphan_files_removed, orphan_dirs_removed

    async def prune_media_orphans(
        self,
        *,
        tmp_grace_sec: int = MEDIA_TMP_GRACE_SEC,
        batch_limit: int = 500,
    ) -> MediaPruneStats:
        """Clean expired reservations, stale .tmp files, and orphan media with zero clean writes."""
        deferred_retried = 0
        if self.coordinator.has_pending_unlinks():
            deferred_retried = await self.coordinator.retry_pending_unlinks()

        now_ms = self.clock.now_ms()
        media_exists = await asyncio.to_thread(self.media_dir.exists)
        expired_check = await self._read_fetchone(
            "SELECT 1 FROM artifact_reservations WHERE expires_at_ms <= ? LIMIT 1",
            (now_ms,),
        )

        # Fast-path: zero SQLite writes and zero SSD writes when store is clean.
        if not media_exists and expired_check is None:
            return MediaPruneStats(deferred_retried=deferred_retried)

        reservations_removed = 0
        if expired_check is not None:
            reservations_removed = await self._prune_expired_reservations(now_ms)

        if not media_exists:
            return MediaPruneStats(
                reservations_removed=reservations_removed,
                deferred_retried=deferred_retried,
            )

        # Enumerate disk outside coordinator.lock() (P0 #1 & P1 #14).
        dirs, tmp_files, media_files, empty_dirs, next_cursor = await asyncio.to_thread(
            self._scan_media_dir_sync,
            max(1, int(batch_limit)),
            self._gc_resume_after,
        )
        self._gc_resume_after = next_cursor
        if not dirs:
            return MediaPruneStats(
                reservations_removed=reservations_removed,
                deferred_retried=deferred_retried,
            )

        all_art_ids = {aid for aid, _p in dirs}
        all_media_ids = {mid for _aid, mid, _ext, _p in media_files if MEDIA_ID_RE.fullmatch(mid)}
        valid_owners = await self._batch_existing_owners(all_art_ids, now_ms)
        valid_media = await self._batch_existing_media(all_media_ids)

        cand_tmps, cand_files, cand_orphan_dirs = self._collect_prune_candidates(
            dirs, tmp_files, media_files, valid_owners, valid_media, tmp_grace_sec
        )

        # Clean store fast exit: zero lock acquisition and zero SSD writes.
        if not any((cand_tmps, cand_files, cand_orphan_dirs, empty_dirs)):
            return MediaPruneStats(
                reservations_removed=reservations_removed,
                deferred_retried=deferred_retried,
            )

        tmp_removed, orphan_files_removed, orphan_dirs_removed = await self._apply_prune_candidates(
            cand_tmps, cand_files, cand_orphan_dirs, empty_dirs, tmp_grace_sec
        )

        return MediaPruneStats(
            tmp_removed=tmp_removed,
            orphan_files_removed=orphan_files_removed,
            orphan_dirs_removed=orphan_dirs_removed,
            reservations_removed=reservations_removed,
            deferred_retried=deferred_retried,
        )
