"""Field types shared by the schemas: money and a currency code.
(From Positive Vibes' `app/schemas/common.py`.)"""

from decimal import Decimal
from typing import Annotated

from pydantic import Field, StringConstraints

# What a Numeric(12, 2) column holds: up to 9 999 999 999.99, never negative
Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]

# An amount that moved: more than zero — the kind says which way it went
PositiveMoney = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]

# "eur" is EUR; three letters and nothing else
Currency = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{3}$")
]


def to_float(value: Decimal | None) -> float | None:
    """Exact in the database, a plain number on the wire."""
    return None if value is None else float(value)
