"""Admin-only runtime settings for external providers."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.src.app.api.deps import require_admin, require_human_admin
from backend.src.app.core.config import Settings, get_settings
from backend.src.app.core.security import verify_password
from backend.src.app.db.session import get_db
from backend.src.app.schemas.settings import (
    ApiTennisConnectionTestRequest,
    ApiTennisConnectionTestResponse,
    ApiTennisKeyUpdateRequest,
    ApiTennisKeyUpdateResponse,
    ApiTennisProviderSettingsRead,
    ScheduledJobListResponse,
    ScheduledJobRead,
    ScheduledJobUpdateRequest,
)
from backend.src.app.services.runtime_secrets import (
    API_TENNIS_SECRET_KEY,
    RuntimeSecretError,
    api_tennis_secret_status,
    set_runtime_secret,
)
from backend.src.app.services.scheduled_job_settings import (
    ScheduledJobSettingsError,
    get_job_definition,
    list_scheduled_jobs,
    request_job_run,
    update_scheduled_job,
)
from backend.src.app.services.subscription_dashboard import log_admin_action
from backend.src.entity.admin_user import AdminUser
from backend.src.utility.request_api import ApiTennisError, request_api

router = APIRouter(
    prefix="/settings",
    tags=["settings"],
    dependencies=[Depends(require_admin)],
)


def _provider_settings(
    db: Session, settings: Settings
) -> ApiTennisProviderSettingsRead:
    secret_status = api_tennis_secret_status(db, settings=settings)
    return ApiTennisProviderSettingsRead(
        environment=settings.app_env,
        base_url=(settings.api_tennis_base or "").strip() or None,
        timeout_seconds=settings.api_tennis_timeout,
        **secret_status,
    )


def _clean_api_key(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) < 8 or len(cleaned) > 512:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="La chiave deve contenere tra 8 e 512 caratteri.",
        )
    return cleaned


def _verify_provider_key(api_key: str) -> None:
    try:
        request_api(method="get_events", api_key_override=api_key)
    except ApiTennisError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Chiave non salvata: verifica API-Tennis fallita. {exc}",
        ) from exc


@router.get(
    "/providers/api-tennis",
    response_model=ApiTennisProviderSettingsRead,
)
def read_api_tennis_settings(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ApiTennisProviderSettingsRead:
    try:
        return _provider_settings(db, settings)
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503, detail="Database non disponibile."
        ) from exc


@router.post(
    "/providers/api-tennis/test",
    response_model=ApiTennisConnectionTestResponse,
)
def test_api_tennis_connection(
    payload: ApiTennisConnectionTestRequest,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ApiTennisConnectionTestResponse:
    candidate = None
    if payload.api_key is not None:
        candidate = _clean_api_key(payload.api_key.get_secret_value())

    try:
        if candidate is None:
            provider_status = _provider_settings(db, settings)
            if not provider_status.usable:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Nessuna chiave API-Tennis utilizzabile è configurata.",
                )
            request_api(method="get_events")
        else:
            _verify_provider_key(candidate)
    except HTTPException:
        raise
    except ApiTennisError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Connessione API-Tennis fallita. {exc}",
        ) from exc
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503, detail="Database non disponibile."
        ) from exc

    return ApiTennisConnectionTestResponse(
        ok=True,
        message="Connessione API-Tennis verificata correttamente.",
    )


@router.patch(
    "/providers/api-tennis/key",
    response_model=ApiTennisKeyUpdateResponse,
)
def update_api_tennis_key(
    payload: ApiTennisKeyUpdateRequest,
    admin: Annotated[AdminUser, Depends(require_human_admin)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ApiTennisKeyUpdateResponse:
    if not verify_password(
        payload.admin_password.get_secret_value(), admin.password_hash
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password amministratore non valida.",
        )

    api_key = _clean_api_key(payload.api_key.get_secret_value())
    verified = False
    if payload.verify_before_save:
        _verify_provider_key(api_key)
        verified = True

    try:
        row = set_runtime_secret(
            db,
            settings=settings,
            key=API_TENNIS_SECRET_KEY,
            value=api_key,
            updated_by=admin.username,
        )
        log_admin_action(
            db,
            admin=admin,
            action="provider_secret_update",
            target_type="runtime_secret",
            target_id=API_TENNIS_SECRET_KEY,
            description="Chiave API-Tennis aggiornata dalle impostazioni.",
            context={
                "provider": "api-tennis",
                "environment": settings.app_env,
                "fingerprint": row.fingerprint,
                "verified_before_save": verified,
            },
            commit=False,
        )
        db.commit()
        db.refresh(row)
        current = _provider_settings(db, settings)
    except RuntimeSecretError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503, detail="Database non disponibile."
        ) from exc

    return ApiTennisKeyUpdateResponse(
        message="Nuova chiave API-Tennis salvata e attivata.",
        verified=verified,
        settings=current,
    )


@router.get("/scheduled-jobs", response_model=ScheduledJobListResponse)
def read_scheduled_jobs(
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ScheduledJobListResponse:
    try:
        return ScheduledJobListResponse(
            timezone=settings.scheduled_reports_timezone,
            items=list_scheduled_jobs(db, settings),
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503, detail="Database non disponibile."
        ) from exc


@router.get("/models/training-history")
def read_model_training_history(
    _admin: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    market: str | None = None,
    artifact: str | None = None,
    source: str | None = None,
    in_production: bool | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    with_features: bool = False,
) -> dict:
    """Storico addestramenti modelli: mercato, versione, in produzione, metriche, dati e feature usati."""
    from backend.src.app.ml import model_store

    try:
        return model_store.list_history(
            db,
            market=market,
            artifact=artifact,
            source=source,
            in_production=in_production,
            limit=limit,
            offset=offset,
            with_features=with_features,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Database non disponibile.") from exc


@router.get("/models/production-check")
def read_model_production_check(
    _admin: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> dict:
    """Ogni modello in produzione: file nel bucket, impronta uguale a quella registrata, caricabile."""
    from backend.src.app.ml import model_store

    if not model_store.bucket_store.is_configured():
        return {"ok": False, "checked": 0, "problems": [{"problem": "bucket non configurato"}], "items": []}
    try:
        return model_store.verify_production(db)
    except SQLAlchemyError as exc:
        raise HTTPException(status_code=503, detail="Database non disponibile.") from exc


@router.post("/scheduled-jobs/{job_key}/run", response_model=ScheduledJobRead)
def run_scheduled_job_now(
    job_key: str,
    admin: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ScheduledJobRead:
    """«Esegui ora»: il worker report-scheduler avvia il job al prossimo giro (anche se disattivato)."""
    try:
        definition = get_job_definition(job_key)
        updated = request_job_run(db, settings, job_key, requested_by=admin.username)
        log_admin_action(
            db,
            admin=admin,
            action="scheduled_job_run_now",
            target_type="scheduled_job",
            target_id=definition.key,
            description=f"Esegui ora: {definition.label}.",
            context={},
            commit=False,
        )
        db.commit()
        return updated
    except ScheduledJobSettingsError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Database non disponibile.") from exc


@router.patch("/scheduled-jobs/{job_key}", response_model=ScheduledJobRead)
def patch_scheduled_job(
    job_key: str,
    payload: ScheduledJobUpdateRequest,
    admin: Annotated[AdminUser, Depends(require_admin)],
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ScheduledJobRead:
    try:
        definition = get_job_definition(job_key)
        updated = update_scheduled_job(
            db,
            settings,
            job_key=job_key,
            enabled=payload.enabled,
            clock_time=payload.clock_time,
            weekday=payload.weekday,
            interval_seconds=payload.interval_seconds,
            updated_by=admin.username,
            commit=False,
        )
        log_admin_action(
            db,
            admin=admin,
            action="scheduled_job_update",
            target_type="scheduled_job",
            target_id=definition.key,
            description=f"Job automatico aggiornato: {definition.label}.",
            context={
                "enabled": updated.enabled,
                "schedule_kind": updated.schedule_kind,
                "clock_time": updated.clock_time,
                "weekday": updated.weekday,
                "interval_seconds": updated.interval_seconds,
            },
            commit=False,
        )
        db.commit()
        return updated
    except ScheduledJobSettingsError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=503, detail="Database non disponibile."
        ) from exc
