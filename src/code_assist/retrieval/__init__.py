"""
Retrieval + memory subsystem.

Goals:
- Deterministic, local-first retrieval (no embeddings required).
- Incremental repo indexing into SQLite (per-repo .code_assist/db.sqlite3).
- Episodic memory: store (failure -> fix) pairs and retrieve by similarity.
"""


