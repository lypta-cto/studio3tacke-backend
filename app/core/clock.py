"""What day it is — for the people using the app, not for the server.

The server runs on UTC; the studio is in Belgrade. Between midnight and one or
two in the morning the two disagree on the date, and an entry stamped "today"
has to mean her today. (From Positive Vibes' `app/core/clock.py`.)
"""

import datetime as dt
from zoneinfo import ZoneInfo

LOCAL_TZ = ZoneInfo("Europe/Belgrade")


def now() -> dt.datetime:
    return dt.datetime.now(LOCAL_TZ)


def today() -> dt.date:
    return now().date()
