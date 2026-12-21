"""Static SQLite SQL queries for outbox scheduling and delivery claiming."""

from __future__ import annotations

# Shared FIFO eligibility predicate is inlined inside each literal query so no
# SQL strings are ever assembled dynamically at runtime.
# An in_flight delivery blocks FIFO even if its artifact was archived;
# only queued/retry_scheduled blockers require an active artifact.
NEXT_WAKEUP_ALL_SQL = """
    SELECT MIN(ts) AS next_ts FROM (
        SELECT MIN(d.next_attempt_at_ms) AS ts
        FROM deliveries d
        JOIN artifacts a ON a.artifact_id = d.artifact_id
        WHERE d.status IN ('queued', 'retry_scheduled')
          AND a.lifecycle_status = 'active'
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d2
              JOIN artifacts a2 ON a2.artifact_id = d2.artifact_id
              WHERE d2.binding_id = d.binding_id
                AND (
                    d2.status = 'in_flight'
                    OR (
                        a2.lifecycle_status = 'active'
                        AND d2.status IN ('queued', 'retry_scheduled')
                        AND d2.seq < d.seq
                    )
                )
          )
        UNION ALL
        SELECT MIN(d.lease_expires_at_ms) AS ts
        FROM deliveries d
        WHERE d.status = 'in_flight'
          AND d.lease_expires_at_ms IS NOT NULL
    )
"""

NEXT_WAKEUP_INFLIGHT_SQL = """
    SELECT MIN(d.lease_expires_at_ms) AS next_ts
    FROM deliveries d
    WHERE d.status = 'in_flight'
      AND d.lease_expires_at_ms IS NOT NULL
"""

NEXT_WAKEUP_FILTERED_SQL = """
    SELECT MIN(ts) AS next_ts FROM (
        SELECT MIN(d.next_attempt_at_ms) AS ts
        FROM deliveries d
        JOIN artifacts a ON a.artifact_id = d.artifact_id
        WHERE d.status IN ('queued', 'retry_scheduled')
          AND a.lifecycle_status = 'active'
          AND EXISTS (
              SELECT 1 FROM json_each(?) AS je
              WHERE d.target_client_id = json_extract(je.value, '$.c')
                AND d.harness = json_extract(je.value, '$.h')
          )
          AND NOT EXISTS (
              SELECT 1 FROM deliveries d2
              JOIN artifacts a2 ON a2.artifact_id = d2.artifact_id
              WHERE d2.binding_id = d.binding_id
                AND (
                    d2.status = 'in_flight'
                    OR (
                        a2.lifecycle_status = 'active'
                        AND d2.status IN ('queued', 'retry_scheduled')
                        AND d2.seq < d.seq
                    )
                )
          )
        UNION ALL
        SELECT MIN(d.lease_expires_at_ms) AS ts
        FROM deliveries d
        WHERE d.status = 'in_flight'
          AND d.lease_expires_at_ms IS NOT NULL
    )
"""

CLAIM_CANDIDATES_SQL = """
    SELECT d.*,
           a.title AS artifact_title,
           a.current_version AS artifact_version,
           sb.binding_revision,
           sb.current_session_id,
           sb.profile AS binding_profile,
           e.action AS event_action,
           e.payload_json AS event_payload_json,
           e.state_snapshot_json AS event_state_json,
           e.state_revision AS event_state_revision,
           e.created_at_ms AS event_created_at_ms
    FROM deliveries d
    JOIN artifacts a ON a.artifact_id = d.artifact_id
    JOIN session_bindings sb ON sb.binding_id = d.binding_id
    JOIN events e ON e.event_id = d.event_id
    WHERE d.status IN ('queued', 'retry_scheduled')
      AND a.lifecycle_status = 'active'
      AND d.next_attempt_at_ms <= ?
      AND d.target_client_id IN (SELECT value FROM json_each(?))
      AND NOT EXISTS (
          SELECT 1 FROM deliveries d2
          JOIN artifacts a2 ON a2.artifact_id = d2.artifact_id
          WHERE d2.binding_id = d.binding_id
            AND (
                d2.status = 'in_flight'
                OR (
                    a2.lifecycle_status = 'active'
                    AND d2.status IN ('queued', 'retry_scheduled')
                    AND d2.seq < d.seq
                )
            )
      )
    ORDER BY d.seq ASC
"""
