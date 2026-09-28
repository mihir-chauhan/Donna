"""A local mock applicant-tracking system for AJAP's end-to-end tests.

See server.py for the flavors it serves; forms.py holds their schemas.
"""
from .server import MockATS

__all__ = ["MockATS"]
