"""Database path validation without importing document parsing."""

import os
from pathlib import Path


def database_path(db, original_db):
    path = (
        db
        or Path(
            os.environ.get("TEXT_ANALYSIS_DB")
            or Path(__file__).with_name("text_analysis.sqlite")
        )
    ).resolve()
    original = Path(original_db).resolve()
    if path == original or (
        path.exists() and original.exists() and path.samefile(original)
    ):
        raise ValueError("页库和原件库必须独立")
    return path
