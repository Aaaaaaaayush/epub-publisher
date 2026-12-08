from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, scoped_session
from app.config.settings import settings
from app.database.base import Base

# Setup database engine
# SQLite-specific arguments: allow multithreaded access and set lock timeout
connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args = {
        "check_same_thread": False,
        "timeout": 60.0
    }

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args
)

# Enable foreign keys and WAL mode for SQLite databases to allow concurrent access
@event.listens_for(engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if settings.DATABASE_URL.startswith("sqlite"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.close()

# Session factories
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
db_session = scoped_session(SessionLocal)

def init_db():
    """Initializes the database schema and creates all tables."""
    # Import models here to register them with the metadata
    from app.models.document import Document, Section
    Base.metadata.create_all(bind=engine)
