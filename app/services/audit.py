"""The audit log (design 5.1, 6.2): written only by the server, in the action's transaction."""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditLog


def record(
    db: Session,
    *,
    action: str,
    entity: str,
    entity_id: object | None = None,
    building_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    change: dict[str, Any] | None = None,
) -> None:
    """Add an entry to the current transaction. ``change`` is stored encrypted."""
    db.add(
        AuditLog(
            building_id=building_id,
            actor_id=actor_id,
            action=action,
            entity=entity,
            entity_id=None if entity_id is None else str(entity_id),
            change=change,
        )
    )
