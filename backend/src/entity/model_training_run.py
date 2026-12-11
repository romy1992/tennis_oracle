"""Storico addestramenti modelli ML + registro di produzione (come Soccer-Oracle).

Una riga per ogni modello addestrato (locale o produzione). La riga con ``in_production=True`` per un
``artifact`` e' quella servita: il file sta nel bucket a ``bucket_key`` e ha impronta ``model_sha256``.
"""

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text
from sqlalchemy.types import JSON

from backend.src.entity.base import Base


class ModelTrainingRun(Base):
    __tablename__ = "model_training_run"

    run_id = Column(String(64), primary_key=True)
    artifact = Column(String(128), nullable=False, index=True)  # es. "v4/voting_ensemble"
    market = Column(String(64), nullable=False, index=True)
    variant = Column(String(64), nullable=True)
    version = Column(Integer, nullable=False)
    stage = Column(String(16), nullable=False)  # candidate | production | archived | rejected
    in_production = Column(Boolean, nullable=False, default=False, index=True)
    promoted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, index=True)
    source = Column(String(16), nullable=False)  # locale | produzione
    job_id = Column(String(64), nullable=True)
    model_name = Column(String(128), nullable=True)
    log_loss = Column(Float, nullable=True)
    brier = Column(Float, nullable=True)
    ece = Column(Float, nullable=True)
    auc = Column(Float, nullable=True)
    accuracy = Column(Float, nullable=True)
    decision = Column(String(32), nullable=True)
    rows = Column(Integer, nullable=True)
    rows_by_year = Column(JSON, nullable=True)
    date_from = Column(String(10), nullable=True)
    date_to = Column(String(10), nullable=True)
    n_features = Column(Integer, nullable=True)
    feature_names = Column(JSON, nullable=True)
    params = Column(JSON, nullable=True)
    metrics = Column(JSON, nullable=True)
    gate = Column(JSON, nullable=True)
    promotions = Column(JSON, nullable=True)
    bucket_key = Column(String(255), nullable=True)
    model_sha256 = Column(String(64), nullable=True)
    model_bytes = Column(Integer, nullable=True)
    git_sha = Column(String(40), nullable=True)
    data_note = Column(Text, nullable=True)
