"""Source selection for the server-rendered screenings browser."""
from dataclasses import dataclass

from sqlalchemy import select

from models import PatientEncounters, Project


@dataclass(frozen=True)
class ScreeningSource:
    value: str = "legacy_zip"

    @classmethod
    def parse(cls, value: str | None) -> "ScreeningSource":
        value = value or "legacy_zip"
        if value in {"legacy_zip", "all"}:
            return cls(value)
        try:
            project_id = int(value)
        except (ValueError, TypeError):
            raise ValueError("Select Legacy ZIPs, all screenings, or a project.") from None
        if project_id <= 0:
            raise ValueError("Project ID must be positive.")
        return cls(str(project_id))

    def apply(self, query):
        if self.value == "legacy_zip":
            return query.filter(PatientEncounters.project_id.is_(None), PatientEncounters.zip_file_id.is_not(None))
        if self.value == "all":
            return query
        return query.filter(PatientEncounters.project_id == int(self.value))


@dataclass(frozen=True)
class ScreeningProjectOption:
    id: int
    title: str


def project_options(db, authorized_query) -> tuple[ScreeningProjectOption, ...]:
    """Offer only projects represented within the already authorized row scope."""
    project_ids = authorized_query.order_by(None).with_entities(PatientEncounters.project_id).distinct()
    return tuple(ScreeningProjectOption(row.id, row.title) for row in db.execute(
        select(Project.id, Project.title).where(Project.id.in_(project_ids.statement)).order_by(Project.title, Project.id)
    ))
