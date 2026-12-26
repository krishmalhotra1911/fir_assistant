"""
app/db/base_class.py
--------------------
Declarative base for all SQLAlchemy ORM models.
Kept separate from app/db/base.py to avoid circular imports.
"""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Shared declarative base for all models."""
    pass
