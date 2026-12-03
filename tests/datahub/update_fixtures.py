"""Small registry fixtures for update transaction and cadence tests."""

from pathlib import Path

from datahub import DB_PATH
from datahub.registration import BUSINESS_TARGET, Registry, Schedule, scheduled


def source(tables, fetch, params=None, **schedule):
    names = tuple(tables.split("|"))
    return scheduled(tables, names, fetch, Schedule("fixture", **schedule), params=params)


def fixture_registry(entries, path=DB_PATH):
    return Registry({dataset.id: dataset for dataset, _ in entries},
                    {source.id: source for _, source in entries}, {}, {BUSINESS_TARGET: Path(path)})
