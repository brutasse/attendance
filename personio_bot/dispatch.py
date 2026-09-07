from typing import Any


def allocate_targets(total: int, splits: dict[str, int]) -> dict[str, int]:
    """Distribute `total` days across projects by percentage split.

    Returns integer counts that sum exactly to `total`. Rounding remainder is
    distributed one day at a time in the given (config) order.
    """
    targets = {name: int(round(total * pct / 100)) for name, pct in splits.items()}
    diff = total - sum(targets.values())
    order = list(splits)
    i = 0
    while diff > 0:
        targets[order[i % len(order)]] += 1
        diff -= 1
        i += 1
    i = 0
    while diff < 0:
        name = order[i % len(order)]
        if targets[name] > 0:
            targets[name] -= 1
            diff += 1
        i += 1
    return targets


def next_project(
    counts: dict[str, int], targets: dict[str, int], order: list[str]
) -> str:
    """Pick the next project (in `order`) still below its target, incrementing it.

    Raises if no project is below target, which means the allocation is
    exhausted and something is inconsistent.
    """
    for name in order:
        if counts[name] < targets.get(name, 0):
            counts[name] += 1
            return name
    raise ValueError("project allocation exhausted unexpectedly")


class Dispatcher:
    def __init__(self, projects: dict[str, Any]):
        self.projects: list[tuple[str, int]] = [
            (name, data["time_split"]) for name, data in projects.items()
        ]
        self._build_bucket()
        self._index = 0

    def _build_bucket(self) -> None:
        bucket = []
        for name, percentage in self.projects:
            bucket.extend([name] * percentage)
        self._bucket = bucket

    def get_next_project(self) -> str:
        if not self._bucket:
            raise ValueError("No projects configured")

        project = self._bucket[self._index]
        self._index = (self._index + 1) % len(self._bucket)
        return project

    def reset(self) -> None:
        self._index = 0
