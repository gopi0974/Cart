import logging
import time
from contextlib import contextmanager
from typing import Generator
from fastapi import HTTPException, status
from sqlalchemy import create_engine, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from app.config import settings

logger = logging.getLogger("smartcart.database")

database_ok: bool = False
engine = None
SessionLocal = None
Base = declarative_base()

if settings.DATABASE_URL:
    is_sqlite = settings.DATABASE_URL.startswith("sqlite")
    connect_args = {"check_same_thread": False} if is_sqlite else {"connect_timeout": 10}

    engine_kwargs = {
        "connect_args": connect_args,
        "echo": False,
    }

    if not is_sqlite:
        # Optimized connection pool configuration for Supabase session pooler
        engine_kwargs.update({
            "pool_size": 5,
            "max_overflow": 5,
            "pool_recycle": 300,
            "pool_pre_ping": True,
            "pool_timeout": 20,
        })

    try:
        engine = create_engine(settings.DATABASE_URL, **engine_kwargs)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        logger.info(f"Database engine created for dialect: {engine.dialect.name}")
    except Exception as e:
        logger.error(f"Failed to create database engine with configured DATABASE_URL: {e}")
        engine = None
        SessionLocal = None
else:
    logger.warning("DATABASE_URL is not set. Database is offline.")

_last_db_check_time: float = 0.0
_last_db_check_result: bool = False

def check_db_health(max_age_seconds: float = 0.0) -> bool:
    """
    Verify live database connectivity via active pre-ping SELECT 1.
    If max_age_seconds > 0, returns cached result if within threshold to avoid excessive queries.
    """
    global database_ok, _last_db_check_time, _last_db_check_result
    now = time.time()
    if max_age_seconds > 0.0 and (now - _last_db_check_time) < max_age_seconds:
        return _last_db_check_result

    if engine is None:
        database_ok = False
        _last_db_check_result = False
        _last_db_check_time = now
        return False
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        database_ok = True
        _last_db_check_result = True
        _last_db_check_time = now
        return True
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        database_ok = False
        _last_db_check_result = False
        _last_db_check_time = now
        return False

def get_db() -> Generator[Session, None, None]:
    """
    Dependency that yields a database session.
    If database connection is offline, immediately returns HTTP 503 Service Unavailable.
    Never silently falls back to SQLite in production.
    """
    if SessionLocal is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable: DATABASE_URL not configured. Writes and reads disabled."
        )

    # If currently flagged not OK, perform an active probe to check for recovery
    if not database_ok and not check_db_health():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable: Unable to establish connection to PostgreSQL. Writes and reads disabled."
        )

    db = SessionLocal()
    try:
        yield db
    except Exception as e:
        db.rollback()
        raise e
    finally:
        db.close()

@contextmanager
def open_ws_db_session(websocket=None):
    """
    Yields a short-lived SQLAlchemy Session for WebSocket auth/events and immediately
    closes it so idle WebSockets never hold database pool connections open.
    Honors FastAPI dependency_overrides[get_db] during tests.
    """
    override = None
    if websocket is not None:
        ws_app = getattr(websocket, "app", None)
        if ws_app is not None and hasattr(ws_app, "dependency_overrides"):
            override = ws_app.dependency_overrides.get(get_db)

    if override is not None:
        gen = override()
        db = next(gen)
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        finally:
            try:
                next(gen, None)
            except Exception:
                pass
    else:
        if SessionLocal is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database service unavailable: DATABASE_URL not configured."
            )
        if not database_ok and not check_db_health():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database service unavailable: Unable to establish connection to PostgreSQL."
            )
        db = SessionLocal()
        try:
            yield db
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

def init_db():
    """Run migrations and ensure database schema is up-to-date."""
    global database_ok
    import app.models as _models  # Register all models with Base.metadata
    _ = _models

    if engine is None or not check_db_health():
        logger.error("Cannot initialize database schema: Database engine is unreachable.")
        database_ok = False
        return

    # 1. Run Alembic migrations automatically up to latest revision (head)
    try:
        from app.migrations import run_db_migrations
        mig_ok = run_db_migrations("head")
        if not mig_ok:
            logger.warning("Alembic migrations did not complete cleanly; falling back to Base.metadata.create_all.")
    except Exception as e:
        logger.warning(f"Alembic auto-migration exception ({e}); falling back to Base.metadata.create_all.")

    # 2. Safety fallback for any newly registered models
    try:
        Base.metadata.create_all(bind=engine)
    except Exception as ce:
        logger.warning(f"create_all safety check encountered: {ce}")
    database_ok = True
    logger.info(f"Database schema initialized on engine: {engine.name}")
