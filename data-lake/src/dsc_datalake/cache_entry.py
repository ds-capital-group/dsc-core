"""Coverage, partition references and schema/source compatibility for one dataset/key.

Entries live inside immutable group manifests. Legacy per-item JSON entries are read only
when no shared group head exists; the group head is the current publication point.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from dsc_datalake.dataset import Dataset
from dsc_datalake.date_ranges import ONE_DAY, DateRange, find_missing_ranges, merge_ranges, span

ENTRY_FILE_NAME = "_cache_entry.json"
ENTRY_FORMAT_VERSION = 1


@dataclass(frozen=True)
class StoredRange:
    """A stretch of days that is stored, and when it was fetched."""

    start: date
    end: date
    fetched_at: datetime

    @property
    def days(self) -> DateRange:
        return DateRange(self.start, self.end)

    def last_settled_day(self, dataset: Dataset) -> date:
        """Days up to this one are final. Later days were fetched too soon and may still change."""
        fetched_day = self.fetched_at.astimezone(dataset.timezone).date()
        return fetched_day - timedelta(days=dataset.settle_days)

    def settled_days(self, dataset: Dataset) -> DateRange | None:
        """The part of this range that is final, or None."""
        end = min(self.end, self.last_settled_day(dataset))
        return DateRange(self.start, end) if self.start <= end else None

    def provisional_days(self, dataset: Dataset) -> DateRange | None:
        """The part of this range that may still change, or None."""
        start = max(self.start, self.last_settled_day(dataset) + ONE_DAY)
        return DateRange(start, self.end) if start <= self.end else None


@dataclass
class CacheEntry:
    """What's stored for one key of one dataset."""

    dataset: str
    dataset_version: int
    source: str
    source_settings: dict[str, Any]
    key: dict[str, str]
    files: list[str]
    row_count: int
    updated_at: datetime
    stored_ranges: list[StoredRange] = field(default_factory=list)
    """For DATE_RANGE datasets: the stored days, and when each part was fetched."""
    snapshot_fetched_at: datetime | None = None
    """For SNAPSHOT datasets: when the snapshot was fetched."""

    storage_folder: str | None = None
    file_periods: dict[str, str] = field(default_factory=dict)
    file_hashes: dict[str, str] = field(default_factory=dict)

    def stored_days(self) -> list[DateRange]:
        """All stored days, joined into as few ranges as possible."""
        return merge_ranges(piece.days for piece in self.stored_ranges)

    def span(self) -> DateRange | None:
        """From the first stored day to the last, or None if nothing is stored."""
        return span(self.stored_days())

    def settled_days(self, dataset: Dataset) -> list[DateRange]:
        """The stored days that are final."""
        settled = (piece.settled_days(dataset) for piece in self.stored_ranges)
        return merge_ranges(days for days in settled if days is not None)

    def stale_days(self, dataset: Dataset, now: datetime) -> list[DateRange]:
        """Provisional days that should be fetched again, because a newer day has completed since."""
        latest_ready = dataset.latest_ready_moment(now)
        stale = []
        for piece in self.stored_ranges:
            provisional = piece.provisional_days(dataset)
            if provisional is not None and piece.fetched_at < latest_ready:
                stale.append(provisional)
        return merge_ranges(stale)

    def is_snapshot_stale(self, dataset: Dataset, now: datetime) -> bool:
        """True if the stored snapshot is older than the dataset allows."""
        if self.snapshot_fetched_at is None:
            return True
        if not dataset.revalidate_cached:
            return False
        return now - self.snapshot_fetched_at > dataset.snapshot_max_age

    def last_fetched_at(self) -> datetime | None:
        """The most recent time any part of this item was fetched."""
        times = [piece.fetched_at for piece in self.stored_ranges]
        if self.snapshot_fetched_at is not None:
            times.append(self.snapshot_fetched_at)
        return max(times) if times else None

    def to_json(self) -> dict[str, Any]:
        """The entry as plain JSON-friendly values."""
        return {
            "format_version": ENTRY_FORMAT_VERSION,
            "dataset": self.dataset,
            "dataset_version": self.dataset_version,
            "source": self.source,
            "source_settings": self.source_settings,
            "key": self.key,
            "files": self.files,
            "storage_folder": self.storage_folder,
            "file_periods": self.file_periods,
            "file_hashes": self.file_hashes,
            "row_count": self.row_count,
            "updated_at": self.updated_at.isoformat(),
            "stored_ranges": [
                {
                    "start": piece.start.isoformat(),
                    "end": piece.end.isoformat(),
                    "fetched_at": piece.fetched_at.isoformat(),
                }
                for piece in self.stored_ranges
            ],
            "snapshot_fetched_at": (
                self.snapshot_fetched_at.isoformat() if self.snapshot_fetched_at else None
            ),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> CacheEntry:
        """Rebuild an entry from what `to_json` produced."""
        if data.get("format_version") != ENTRY_FORMAT_VERSION:
            raise ValueError(f"Unknown cache entry format: {data.get('format_version')!r}")
        snapshot_fetched_at = data.get("snapshot_fetched_at")
        return cls(
            dataset=data["dataset"],
            dataset_version=data["dataset_version"],
            source=data["source"],
            source_settings=data["source_settings"],
            key=data["key"],
            files=list(data["files"]),
            storage_folder=data.get("storage_folder"),
            file_periods=dict(data.get("file_periods", {})),
            file_hashes=dict(data.get("file_hashes", {})),
            row_count=data["row_count"],
            updated_at=datetime.fromisoformat(data["updated_at"]),
            stored_ranges=[
                StoredRange(
                    start=date.fromisoformat(piece["start"]),
                    end=date.fromisoformat(piece["end"]),
                    fetched_at=datetime.fromisoformat(piece["fetched_at"]),
                )
                for piece in data["stored_ranges"]
            ],
            snapshot_fetched_at=(
                datetime.fromisoformat(snapshot_fetched_at) if snapshot_fetched_at else None
            ),
        )


def add_stored_range(
    existing: list[StoredRange], new: StoredRange, dataset: Dataset
) -> list[StoredRange]:
    """Record that the days in `new` were just fetched.

    The new range replaces any older record of the same days. Neighbouring ranges whose days are
    all final are joined, because their exact fetch times no longer matter.
    """
    pieces = []
    for old in existing:
        for leftover in find_missing_ranges(old.days, [new.days]):
            pieces.append(StoredRange(leftover.start, leftover.end, old.fetched_at))
    pieces.append(new)
    pieces.sort(key=lambda piece: piece.start)

    joined: list[StoredRange] = []
    for piece in pieces:
        if joined and _can_join(joined[-1], piece, dataset):
            last = joined[-1]
            joined[-1] = StoredRange(
                last.start, max(last.end, piece.end), max(last.fetched_at, piece.fetched_at)
            )
        else:
            joined.append(piece)
    return joined


def _can_join(first: StoredRange, second: StoredRange, dataset: Dataset) -> bool:
    """Two ranges can be joined if they touch and every day in both of them is final."""
    touching = second.start <= first.end + ONE_DAY
    both_final = (
        first.provisional_days(dataset) is None and second.provisional_days(dataset) is None
    )
    return touching and both_final
