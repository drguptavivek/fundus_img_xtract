"""Per-route Remidio API activity for project-facing summaries.

Reports, for each routing profile of a project, its routes with the number of
EncounterSets routed through them, the most recent exam date and the count in
the trailing window. Dates use the Remidio exam date (the same date routing
windows are matched on), falling back to when the encounter was routed.
"""
from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from auth.utils import utcnow
from models import LabUnit, RemidioExam
from upload_profiles.models import ProjectUploadProfile

from .models import (
    ProjectUploadProfileRemidioApiBinding,
    RemidioApiExamEncounter,
    RemidioApiRoutingProfile,
    RemidioApiSourceRule,
)

RECENT_WINDOW_DAYS = 30


@dataclass(frozen=True)
class RemidioApiRouteActivityDTO:
    id: int
    upload_profile_name: str | None
    connection_name: str | None
    site_name: str | None
    site_custom_identifier: str | None
    device_type: str | None
    lab_unit_name: str | None
    hospital_name: str | None
    camera_name: str | None
    active_from_date: date | None
    active_to_date: date | None
    active: bool
    remark: str | None
    routed_encounter_count: int
    last_exam_at: datetime | None
    recent_encounter_count: int


@dataclass(frozen=True)
class RemidioApiRoutingProfileActivityDTO:
    id: int
    name: str
    description: str | None
    active: bool
    routes: tuple[RemidioApiRouteActivityDTO, ...]
    routed_encounter_count: int
    recent_encounter_count: int
    last_exam_at: datetime | None


def project_route_activity(
    db: Session,
    *,
    project_id: int,
    lab_unit_ids: Collection[int],
    now: datetime | None = None,
    recent_days: int = RECENT_WINDOW_DAYS,
) -> tuple[RemidioApiRoutingProfileActivityDTO, ...]:
    """Return the project's routing profiles with routes limited to ``lab_unit_ids``.

    Profiles with no route in scope are omitted.
    """
    if not lab_unit_ids:
        return ()
    profiles = db.execute(
        select(RemidioApiRoutingProfile)
        .where(RemidioApiRoutingProfile.project_id == project_id)
        .options(
            selectinload(RemidioApiRoutingProfile.routes)
            .selectinload(ProjectUploadProfileRemidioApiBinding.source_rule)
            .selectinload(RemidioApiSourceRule.connection),
            selectinload(RemidioApiRoutingProfile.routes)
            .selectinload(ProjectUploadProfileRemidioApiBinding.source_rule)
            .selectinload(RemidioApiSourceRule.site),
            selectinload(RemidioApiRoutingProfile.routes)
            .selectinload(ProjectUploadProfileRemidioApiBinding.project_profile)
            .selectinload(ProjectUploadProfile.profile),
            selectinload(RemidioApiRoutingProfile.routes)
            .selectinload(ProjectUploadProfileRemidioApiBinding.lab_unit)
            .selectinload(LabUnit.hospital),
            selectinload(RemidioApiRoutingProfile.routes)
            .selectinload(ProjectUploadProfileRemidioApiBinding.camera),
        )
        .order_by(RemidioApiRoutingProfile.active.desc(), RemidioApiRoutingProfile.name)
    ).scalars().all()

    allowed = frozenset(lab_unit_ids)
    routes_by_profile = {
        profile.id: [route for route in profile.routes if route.lab_unit_id in allowed]
        for profile in profiles
    }
    stats = _route_stats(
        db,
        binding_ids=[route.id for routes in routes_by_profile.values() for route in routes],
        since=(now or utcnow()) - timedelta(days=recent_days),
    )

    result = []
    for profile in profiles:
        routes = tuple(
            sorted(
                (_route_dto(route, stats.get(route.id)) for route in routes_by_profile[profile.id]),
                key=lambda row: (
                    not row.active,
                    row.site_custom_identifier or "",
                    row.device_type or "",
                    row.active_from_date or date.min,
                    row.id,
                ),
            )
        )
        if not routes:
            continue
        last_dates = [row.last_exam_at for row in routes if row.last_exam_at is not None]
        result.append(RemidioApiRoutingProfileActivityDTO(
            id=profile.id,
            name=profile.name,
            description=profile.description,
            active=profile.active,
            routes=routes,
            routed_encounter_count=sum(row.routed_encounter_count for row in routes),
            recent_encounter_count=sum(row.recent_encounter_count for row in routes),
            last_exam_at=max(last_dates) if last_dates else None,
        ))
    return tuple(result)


def _route_stats(
    db: Session,
    *,
    binding_ids: list[int],
    since: datetime,
) -> dict[int, tuple[int, datetime | None, int]]:
    if not binding_ids:
        return {}
    exam_at = func.coalesce(RemidioExam.exam_date, RemidioApiExamEncounter.created_at)
    rows = db.execute(
        select(
            RemidioApiExamEncounter.remidio_api_binding_id,
            func.count(RemidioApiExamEncounter.id),
            func.max(exam_at),
            func.count(RemidioApiExamEncounter.id).filter(exam_at >= since),
        )
        .join(RemidioExam, RemidioExam.id == RemidioApiExamEncounter.remidio_exam_id)
        .where(RemidioApiExamEncounter.remidio_api_binding_id.in_(binding_ids))
        .group_by(RemidioApiExamEncounter.remidio_api_binding_id)
    ).all()
    return {
        binding_id: (int(total or 0), last_at, int(recent or 0))
        for binding_id, total, last_at, recent in rows
    }


def _route_dto(
    route: ProjectUploadProfileRemidioApiBinding,
    stats: tuple[int, datetime | None, int] | None,
) -> RemidioApiRouteActivityDTO:
    total, last_at, recent = stats or (0, None, 0)
    source = route.source_rule
    project_profile = route.project_profile
    lab_unit = route.lab_unit
    return RemidioApiRouteActivityDTO(
        id=route.id,
        upload_profile_name=project_profile.profile.name if project_profile and project_profile.profile else None,
        connection_name=source.connection.name if source and source.connection else None,
        site_name=source.site.site_name if source and source.site else None,
        site_custom_identifier=source.site_custom_identifier if source else None,
        device_type=source.remidio_device_type if source else None,
        lab_unit_name=lab_unit.name if lab_unit else None,
        hospital_name=lab_unit.hospital.name if lab_unit and lab_unit.hospital else None,
        camera_name=route.camera.name if route.camera else None,
        active_from_date=route.active_from_date,
        active_to_date=route.active_to_date,
        active=bool(route.active),
        remark=route.remark,
        routed_encounter_count=total,
        last_exam_at=last_at,
        recent_encounter_count=recent,
    )
