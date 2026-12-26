import logging
from pathlib import Path
from typing import Any

import duckdb

logger = logging.getLogger(__name__)


class DatasetUnavailable(Exception):
    """A local catalog could not be read."""


class DuckDBQueryService:
    def query(self, path: Path, statement: str, *parameters: object) -> list[dict[str, Any]]:
        if not path.is_file():
            logger.warning("Local Parquet file is missing or unreadable: %s", path)
            raise DatasetUnavailable

        try:
            # Each synchronous request gets its own connection. Queries only scan local Parquet.
            with duckdb.connect(config={
                "threads": "2",
                "autoinstall_known_extensions": "false",
                "autoload_known_extensions": "false",
            }) as connection:
                cursor = connection.execute(statement, [str(path), *parameters])
                columns = [column[0] for column in cursor.description]
                return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        except duckdb.Error as error:
            logger.warning("Could not query local Parquet (%s): %s", path.name, error)
            raise DatasetUnavailable from error
