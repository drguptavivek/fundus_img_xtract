"""Detach late targets that strand submitted EncounterSet packages

Packages 560/645/646 (live) completed their resident stage on 2026-09-01, but
re-running EncounterSet task creation on 2026-09-07 and later attached two
previously unscoped DR image tasks to each package. Those targets were never
part of the submitted stage, so ``complete_package_submission`` can never be
satisfied and Resident 2 can never open the package.

This detaches such targets: a task that belongs to a package with a complete
resident submission, is not covered by any complete resident submission of
that package, and carries no human grade. It is returned to a standalone task
(as it was before it was attached) and the detachment is recorded in the
package's ``metadata_json.detached_late_targets`` so ``downgrade`` can restore
it. Task creation now refuses to add targets to graded packages, so this does
not recur.

Revision ID: aac5cf96157b
Revises: 79edc139202b
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op


revision: str = "aac5cf96157b"
down_revision: Union[str, Sequence[str], None] = "79edc139202b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Idempotent: a detached task no longer belongs to the package, so a
    # re-run selects nothing. The unscoped-uniqueness index
    # (encounter_set_image_id, disease_id WHERE package IS NULL) is respected
    # by skipping any target that already has a standalone twin.
    op.execute(
        """
        WITH late AS (
            SELECT t.id AS task_id,
                   t.encounter_set_package_id AS package_id,
                   t.encounter_set_scope_id AS scope_id
            FROM grading_tasks t
            WHERE t.encounter_set_package_id IS NOT NULL
              AND t.state = 'pending'
              AND EXISTS (
                  SELECT 1 FROM encounter_set_grading_submissions s
                  WHERE s.encounter_set_package_id = t.encounter_set_package_id
                    AND s.role_slot = 'resident'
                    AND s.is_complete
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM encounter_set_grading_submissions s
                  JOIN encounter_set_grading_submission_items i
                    ON i.submission_id = s.id
                  WHERE s.encounter_set_package_id = t.encounter_set_package_id
                    AND s.role_slot = 'resident'
                    AND s.is_complete
                    AND i.task_id = t.id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM grades g
                  WHERE g.task_id = t.id
                    AND g.role_slot IN ('resident', 'resident2', 'arbitrator', 'review')
              )
              AND NOT EXISTS (
                  SELECT 1 FROM grading_tasks twin
                  WHERE twin.encounter_set_package_id IS NULL
                    AND twin.disease_id = t.disease_id
                    AND (
                        (t.encounter_set_image_id IS NOT NULL
                         AND twin.encounter_set_image_id = t.encounter_set_image_id)
                        OR (t.patient_encounter_id IS NOT NULL
                            AND twin.patient_encounter_id = t.patient_encounter_id)
                    )
              )
        ),
        recorded AS (
            UPDATE encounter_set_grading_packages p
            SET metadata_json = jsonb_set(
                    COALESCE(p.metadata_json, '{}'::jsonb),
                    '{detached_late_targets}',
                    COALESCE(p.metadata_json -> 'detached_late_targets', '[]'::jsonb)
                    || (
                        SELECT jsonb_agg(jsonb_build_object(
                            'task_id', late.task_id,
                            'scope_id', late.scope_id,
                            'revision', 'aac5cf96157b'
                        ) ORDER BY late.task_id)
                        FROM late WHERE late.package_id = p.id
                    )
                ),
                updated_at = now()
            WHERE p.id IN (SELECT package_id FROM late)
            RETURNING p.id
        )
        UPDATE grading_tasks t
        SET encounter_set_package_id = NULL,
            encounter_set_scope_id = NULL,
            updated_at = now()
        FROM late
        WHERE t.id = late.task_id
        """
    )


def downgrade() -> None:
    # Re-attach exactly the targets this revision recorded, then drop the
    # record. Targets whose package or scope no longer exists stay detached.
    op.execute(
        """
        UPDATE grading_tasks t
        SET encounter_set_package_id = p.id,
            encounter_set_scope_id = (entry ->> 'scope_id')::int,
            updated_at = now()
        FROM encounter_set_grading_packages p,
             jsonb_array_elements(p.metadata_json -> 'detached_late_targets') AS entry
        WHERE entry ->> 'revision' = 'aac5cf96157b'
          AND t.id = (entry ->> 'task_id')::int
          AND t.encounter_set_package_id IS NULL
          AND EXISTS (
              SELECT 1 FROM encounter_set_grading_scopes sc
              WHERE sc.id = (entry ->> 'scope_id')::int
                AND sc.encounter_set_package_id = p.id
          )
        """
    )
    op.execute(
        """
        UPDATE encounter_set_grading_packages p
        SET metadata_json = CASE
                WHEN jsonb_array_length(kept.items) = 0
                    THEN p.metadata_json - 'detached_late_targets'
                ELSE jsonb_set(p.metadata_json, '{detached_late_targets}', kept.items)
            END
        FROM (
            SELECT p2.id,
                   COALESCE(
                       jsonb_agg(entry) FILTER (
                           WHERE entry ->> 'revision' IS DISTINCT FROM 'aac5cf96157b'
                       ),
                       '[]'::jsonb
                   ) AS items
            FROM encounter_set_grading_packages p2,
                 jsonb_array_elements(p2.metadata_json -> 'detached_late_targets') AS entry
            GROUP BY p2.id
        ) AS kept
        WHERE p.id = kept.id
        """
    )
