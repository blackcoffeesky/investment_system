"""Small registry fixtures for update transaction and cadence tests."""

from pathlib import Path

import pandas as pd

from datahub import DB_PATH
from datahub.core.write import write_dated_series, write_dated_wide, write_long
from datahub.registration import BUSINESS_TARGET, Dataset, Registry, Schedule, scheduled
from datahub.sources.base import dated_series, dated_values


def source(tables, fetch, params=None, **schedule):
    names = tuple(tables.split("|"))
    shape = schedule.pop("shape", "auto")
    if shape == "long":
        schedule.setdefault("backfill", fetch)

    def validate(response):
        if shape == "long":
            return response.assign(date=pd.to_datetime(response["date"]))
        if len(names) > 1:
            return {name: dated_series(response[name]) for name in names}
        return dated_series(response) if isinstance(response, pd.Series) else dated_values(response)

    def write_table(con, table, frame):
        if shape == "long":
            return write_long(con, table, frame)
        writer = write_dated_series if list(frame) == ["date", "value"] else write_dated_wide
        return writer(con, table, frame)

    dataset = Dataset(tables, (BUSINESS_TARGET,), names, validate,
                      inputs=("standard",), write_table=write_table)
    return scheduled(tables, names, fetch, Schedule(shape, **schedule), params=params,
                     dataset=dataset)


def fixture_registry(entries, path=DB_PATH):
    return Registry({dataset.id: dataset for dataset, _ in entries},
                    {source.id: source for _, source in entries}, {}, {BUSINESS_TARGET: Path(path)})
