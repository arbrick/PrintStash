"""PancakeSlicer integration — superuser settings and a status for every user."""

from fastapi import APIRouter, Depends, Response
from sqlmodel import Session

from app.api.edit_preconditions import edit_precondition
from app.core.security import require_superuser, require_user
from app.db.models import User
from app.db.session import get_session
from app.modules.administration import config_edits, config_repository, pancake_config
from app.modules.printing import pancake
from app.schemas.editing import EditPrecondition
from app.schemas.pancake import PancakeConfig, PancakeConfigUpdate, PancakeStatus

router = APIRouter(prefix="/integrations/pancake", tags=["pancake"])

_SECRET_MASK = "********"


def _status(current: pancake_config.PancakeSettings) -> PancakeStatus:
    status = PancakeStatus(
        configured=current.configured,
        printer=current.printer,
        process=current.process,
        import_mode=current.import_mode,
    )
    if current.url is not None and current.token is not None:
        result = pancake.probe(current.url, current.token.get_secret_value())
        status.reachable = result.reachable
        status.checked_at = result.checked_at
        status.error = result.status_error
    return status


def _config(current: pancake_config.PancakeSettings) -> PancakeConfig:
    return PancakeConfig(
        **_status(current).model_dump(),
        url=current.url,
        has_token=current.token is not None,
    )


@router.get("/status", dependencies=[Depends(require_user)])
def get_pancake_status(session: Session = Depends(get_session)) -> PancakeStatus:
    _, row = pancake_config.read(session)
    current = pancake_config.from_row(row)
    session.close()
    return _status(current)


@router.get("", dependencies=[Depends(require_superuser)])
def get_pancake_config(
    response: Response, session: Session = Depends(get_session)
) -> PancakeConfig:
    base, row = pancake_config.read(session)
    current = pancake_config.from_row(row)
    session.close()
    response.headers["ETag"] = config_edits.etag(base)
    return _config(current)


@router.put("", dependencies=[Depends(require_superuser)])
def put_pancake_config(
    body: PancakeConfigUpdate,
    response: Response,
    session: Session = Depends(get_session),
    actor: User = Depends(require_superuser),
    precondition: EditPrecondition = Depends(edit_precondition),
) -> PancakeConfig:
    expected = config_edits.expected_base(precondition)
    config = config_repository.get_or_create(session, commit=False)
    session.flush()
    pancake_config.claim(session, actor, config, expected)
    pancake_config.apply_changes(
        config,
        url=body.url,
        token=None if body.token == _SECRET_MASK else body.token,
        printer=body.printer,
        process=body.process,
        import_mode=body.import_mode,
    )
    session.add(config)
    session.flush()
    base, row = pancake_config.read(session)
    session.commit()
    session.refresh(row)
    pancake_config.publish(row)
    current = pancake_config.from_row(row)
    session.close()
    response.headers["ETag"] = config_edits.etag(base)
    return _config(current)
