"""PancakeSlicer connection settings: environment defaults and the runtime override.

The caller owns commit/rollback; ``publish`` runs only after a commit.
"""

from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import SecretStr
from sqlalchemy import update
from sqlmodel import Session, col, select

from app.core.config import PancakeImportMode, _overlay, settings
from app.core.errors import ErrorKind, OperationError
from app.db.models import LibraryRevision, SystemConfig, User
from app.schemas.editing import EditingBase

_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class PancakeSettings:
    url: str | None
    token: SecretStr | None
    printer: str | None
    process: str | None
    import_mode: PancakeImportMode

    @property
    def configured(self) -> bool:
        return self.url is not None and self.token is not None


def origin(url: str | None) -> tuple[str, str, int] | None:
    """The scheme, host and port of an acceptable base URL, else None."""
    if not url or any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme not in _DEFAULT_PORTS
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        return None
    return parts.scheme, parts.hostname, port or _DEFAULT_PORTS[parts.scheme]


def _clean_url(url: str) -> str | None:
    url = url.strip().rstrip("/")
    return url if origin(url) else None


def _resolve(
    url_override: str | None,
    token_override: str | None,
    printer: str,
    process: str,
    import_mode: PancakeImportMode,
) -> PancakeSettings:
    env_url = _clean_url(settings.frozen.pancake_url)
    url = _clean_url(url_override) if url_override else env_url
    token = token_override or None
    env_token = settings.frozen.pancake_token.get_secret_value()
    # The environment token belongs to the environment URL's origin.
    if (
        token is None
        and env_token
        and (not url_override or origin(url) == origin(env_url))
    ):
        token = env_token
    return PancakeSettings(
        url=url,
        token=SecretStr(token) if token and url else None,
        printer=printer or None,
        process=process or None,
        import_mode=import_mode,
    )


def from_row(config: SystemConfig | None) -> PancakeSettings:
    """Effective settings for one persisted row."""
    return _resolve(
        None if config is None else config.pancake_url,
        None if config is None else config.pancake_token,
        (config and config.pancake_printer) or settings.frozen.pancake_printer,
        (config and config.pancake_process) or settings.frozen.pancake_process,
        (config and config.pancake_import_mode) or settings.frozen.pancake_import_mode,
    )


def publish(config: SystemConfig) -> None:
    """Project the row onto the runtime overlay; a null column removes its key."""
    values = {
        "pancake_url": config.pancake_url,
        "pancake_token": SecretStr(config.pancake_token)
        if config.pancake_token
        else None,
        "pancake_printer": config.pancake_printer,
        "pancake_process": config.pancake_process,
        "pancake_import_mode": config.pancake_import_mode,
    }
    for key, value in values.items():
        if value:
            _overlay[key] = value
        else:
            _overlay.pop(key, None)


def apply_changes(
    config: SystemConfig,
    *,
    url: str | None = None,
    token: str | None = None,
    printer: str | None = None,
    process: str | None = None,
    import_mode: PancakeImportMode | None = None,
) -> None:
    """None keeps a field; an empty string clears its override."""
    previous = from_row(config).url
    if url is not None:
        cleaned = url.strip().rstrip("/")
        if cleaned and origin(cleaned) is None:
            raise OperationError("pancake_url_invalid", kind=ErrorKind.UNPROCESSABLE)
        config.pancake_url = cleaned or None
        # A stored token belongs to the origin it was saved with.
        if previous is not None and origin(from_row(config).url) != origin(previous):
            config.pancake_token = None
    if token is not None:
        config.pancake_token = token or None
    if printer is not None:
        config.pancake_printer = printer.strip() or None
    if process is not None:
        config.pancake_process = process.strip() or None
    if import_mode is not None:
        config.pancake_import_mode = import_mode


def read(session: Session) -> tuple[EditingBase, SystemConfig | None]:
    config, epoch = session.exec(
        select(SystemConfig, LibraryRevision.epoch)
        .select_from(LibraryRevision)
        .outerjoin(SystemConfig, col(SystemConfig.id) == 1)
        .where(col(LibraryRevision.id) == 1)
        .execution_options(populate_existing=True)
    ).one()
    return EditingBase(
        edit_epoch=epoch,
        edit_version=1 if config is None else config.pancake_edit_version,
    ), config


def claim(
    session: Session,
    actor: User,
    config: SystemConfig,
    base: EditingBase | None,
) -> None:
    """Compare and advance once; an absent base is explicit legacy compatibility."""
    statement = update(SystemConfig).where(col(SystemConfig.id) == 1)
    if base is not None:
        statement = statement.where(
            col(SystemConfig.pancake_edit_version) == base.edit_version,
            select(col(LibraryRevision.epoch))
            .where(col(LibraryRevision.id) == 1)
            .scalar_subquery()
            == base.edit_epoch,
        )
    with session.no_autoflush:
        claimed = session.execute(
            statement.values(
                pancake_edit_version=col(SystemConfig.pancake_edit_version) + 1
            )
            .returning(col(SystemConfig.pancake_edit_version))
            .execution_options(synchronize_session=False)
        ).scalar_one_or_none()
        if claimed is None:
            raise OperationError("edit_conflict", kind=ErrorKind.PRECONDITION_FAILED)
        authority = session.execute(
            select(
                col(User.is_active), col(User.is_superuser), col(User.auth_version)
            ).where(col(User.id) == actor.id)
        ).one_or_none()
        if (
            authority is None
            or not authority.is_active
            or not authority.is_superuser
            or authority.auth_version != actor.auth_version
        ):
            raise OperationError("config_permission_denied", kind=ErrorKind.FORBIDDEN)
        session.refresh(config)
