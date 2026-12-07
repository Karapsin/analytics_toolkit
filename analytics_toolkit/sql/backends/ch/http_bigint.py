"""Lazy native-Python carriers for stock HTTP wide-integer column writers."""

from __future__ import annotations

from collections.abc import Sequence
from types import MethodType
from typing import Any

import numpy as np
import pandas as pd


class PythonIntegerColumn(Sequence[Any]):
    def __init__(
        self, values: Sequence[Any], *, nullable: bool, positions: range | None = None
    ) -> None:
        self.values = values
        self.nullable = nullable
        self.positions = range(len(values)) if positions is None else positions

    def __len__(self) -> int:
        return len(self.positions)

    def __getitem__(self, index: Any) -> Any:
        selected = self.positions[index]
        if isinstance(selected, range):
            return PythonIntegerColumn(self.values, nullable=self.nullable, positions=selected)
        value = self.values[selected]
        if value is None or value is pd.NA:
            if not self.nullable:
                message = "SQL NULL is not writable to a non-nullable ClickHouse integer."
                raise ValueError(message)
            return None
        return int(value) if isinstance(value, np.integer) else value


def write_python_integer_column(datatype: Any, values: Any, dest: Any, context: Any) -> None:
    datatype._atk_integer_writer(  # noqa: SLF001 -- original stock writer retained on private clone.
        PythonIntegerColumn(values, nullable=datatype.nullable), dest, context
    )


def install_python_integer_writer(datatype: Any) -> None:
    from clickhouse_connect.datatypes.numeric import (  # noqa: PLC0415 -- optional HTTP SDK.
        Int128,
        Int256,
        UInt128,
        UInt256,
    )

    if type(datatype) not in {Int128, UInt128, Int256, UInt256}:
        return
    datatype._atk_integer_writer = getattr(  # noqa: SLF001 -- stock writer retained on clone.
        datatype, "_atk_integer_writer", datatype.write_column_data
    )
    datatype.write_column_data = MethodType(write_python_integer_column, datatype)
