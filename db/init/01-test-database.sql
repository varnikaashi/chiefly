-- Runs once, when the Postgres container is first created.
-- Creates a second, separate database for pytest, so tests never touch your
-- development data. The tables themselves are created by Alembic migrations.
CREATE DATABASE shopassist_test;
