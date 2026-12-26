"""InfluxDB 2 as a historian: the home historian that Relay's ``influxdb`` bridge writes.

Relay's bridge writes each reading as a point with the field ``value`` and the tags ``site`` and ``ref`` (the source's
own name, such as a Home Assistant ``entity_id``). A Sigint tag names one series as ``<site>/<ref>``
(``lake/sensor.lake_freezer_temperature``), the way the home namespace in Lattice spells it, or just ``<ref>``.

As a source URL::

    influx+http://influxdb:8086?org=home&bucket=readings      # token from SIGINT_INFLUX_TOKEN
"""

from __future__ import annotations

import io
from typing import Any

import pandas as pd

from ..utils import no_readings


def split_tag(tag: str) -> tuple[str | None, str]:
    """``lake/sensor.x`` -> ``("lake", "sensor.x")``; ``sensor.x`` -> ``(None, "sensor.x")``."""
    site, sep, ref = tag.partition("/")
    return (site, ref) if sep else (None, tag)


def _flux_str(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("${", "\\${") + '"'


def flux(bucket: str, tags: list[str], start: pd.Timestamp | None, end: pd.Timestamp, field: str = "value",
         last: bool = False) -> str:
    """The Flux query for ``tags`` between ``start`` (``None`` for as far back as there is) and ``end``; with ``last``,
    only the newest reading of each series."""
    conds = []
    for t in tags:
        site, ref = split_tag(t)
        c = f"r.ref == {_flux_str(ref)}"
        conds.append(f"({c} and r.site == {_flux_str(site)})" if site else f"({c})")
    return (
        f"from(bucket: {_flux_str(bucket)})\n"
        f"  |> range(start: {start.isoformat() if start is not None else 0}, stop: {end.isoformat()})\n"
        f"  |> filter(fn: (r) => r._field == {_flux_str(field)})\n"
        f"  |> filter(fn: (r) => {' or '.join(conds) or 'false'})\n"
        + ("  |> last()\n" if last else "")
        + '  |> keep(columns: ["_time", "_value", "site", "ref"])'
    )


def parse_csv(text: str, tags: list[str]) -> pd.DataFrame:
    """InfluxDB's CSV answer (one or more tables, blank lines between) as a wide frame, one column per tag."""
    frames = []
    for chunk in (c for c in text.replace("\r\n", "\n").split("\n\n") if c.strip()):
        df = pd.read_csv(io.StringIO(chunk))
        if "_time" in df.columns and len(df):
            frames.append(df)
    if not frames:
        return no_readings(tags)
    df = pd.concat(frames)
    wanted = {split_tag(t): t for t in tags}
    df["tag"] = [wanted.get((s, r)) or wanted.get((None, r)) for s, r in zip(df.get("site", ""), df["ref"])]
    df = df[df["tag"].notna()]
    df["_time"] = pd.to_datetime(df["_time"], utc=True, format="ISO8601")
    df["_value"] = pd.to_numeric(df["_value"], errors="coerce")
    wide = df.pivot_table(index="_time", columns="tag", values="_value", aggfunc="last").sort_index()
    wide.index.name = None
    wide.columns.name = None
    return wide


class InfluxSource:
    """Read tags from InfluxDB 2 over its HTTP API (``/api/v2/query``)."""

    def __init__(
        self,
        url: str,
        org: str = "home",
        bucket: str = "readings",
        token: str | None = None,
        field: str = "value",
        session: Any = None,
        timeout: float = 30.0,
    ):
        import requests

        self.url, self.org, self.bucket, self.field = url.rstrip("/"), org, bucket, field
        self.session = session or requests.Session()
        self.headers = {"Accept": "application/csv", "Content-Type": "application/json"}
        if token:
            self.headers["Authorization"] = f"Token {token}"
        self.timeout = timeout
        self.name = f"influx:{self.url}/{bucket}"

    def read(self, tags: list[str], start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        return self._query(flux(self.bucket, list(tags), start, end, self.field), tags)

    def last(self, tags: list[str], before: pd.Timestamp, after: pd.Timestamp | None = None) -> pd.DataFrame:
        """Each tag's newest reading before ``before``, however old, or since ``after``. A tag can have several series
        (its unit or its Lattice entity changed), so there can be more than one row for it."""
        if after is not None and after >= before:  # Flux refuses an empty range
            return no_readings(tags)
        return self._query(flux(self.bucket, list(tags), after, before, self.field, last=True), tags)

    def _query(self, query: str, tags: list[str]) -> pd.DataFrame:
        body: dict[str, Any] = {
            "query": query,
            "type": "flux",
            "dialect": {"header": True, "annotations": [], "delimiter": ","},
        }
        r = self.session.post(
            f"{self.url}/api/v2/query", params={"org": self.org}, json=body, headers=self.headers, timeout=self.timeout
        )
        r.raise_for_status()
        return parse_csv(r.text, list(tags))
