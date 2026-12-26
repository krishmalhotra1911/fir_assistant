"""
app/db/base.py
--------------
Imports Base and all SQLAlchemy ORM models so Alembic can auto-detect them.
"""

from app.db.base_class import Base  # noqa: F401
from app.models.complaint import Complaint  # noqa: F401
from app.models.fir import FIR  # noqa: F401
from app.models.conversation import Conversation  # noqa: F401
from app.models.user import User  # noqa: F401
