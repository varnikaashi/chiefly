"""Connections to outside services (Gmail, Google Calendar, Google Tasks; later Telegram, LinkedIn).

Each service has an interface (mail.py, calendar.py, tasks.py) and, for now,
one implementation: a fake that keeps its state in Postgres (fake_*.py).
The real Google versions arrive in Milestone 6. Code elsewhere asks
providers.py for "the mail provider" and never knows which one it got.
"""
