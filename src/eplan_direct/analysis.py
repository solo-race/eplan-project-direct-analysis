"""Scoped review candidates, never physical wiring or compliance conclusions."""

from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass

from .model import Function, Project, Text


def in_frame(item: Function | Text, frame: tuple[float, float] | None) -> bool:
    if frame is None:
        return True
    return (
        item.x is not None
        and item.y is not None
        and 0 <= item.x <= frame[0]
        and 0 <= item.y <= frame[1]
    )


@dataclass(frozen=True, slots=True)
class Finding:
    rule: str
    group: str
    tag: str
    definition: int
    function_ids: tuple[int, ...]
    pages: tuple[str, ...]
    observed_ports: int | None = None
    expected_ports: int | None = None


def audit(
    project: Project,
    *,
    group: str | None = None,
    frame: tuple[float, float] | None = None,
    expected_ports: Mapping[int, int] | None = None,
) -> Iterator[Finding]:
    """Check full groups. Port counts always use the whole connection table."""
    expected_ports = expected_ports or {}
    buckets = defaultdict(list)
    for f in project.functions.values():
        page = project.pages.get(f.page_id)
        if page is None or f.kind != 17 or not f.tag or not in_frame(f, frame):
            continue
        if group is not None and group != page.group:
            continue
        expected = expected_ports.get(f.definition)
        ports = len(project.ports(f.id))
        if expected is not None and ports != expected:
            yield Finding(
                "port-count",
                page.group,
                f.tag,
                f.definition,
                (f.id,),
                (page.number,),
                ports,
                expected,
            )
        elif expected is None and f.definition in (501, 502, 1000) and not ports:
            yield Finding("no-ports", page.group, f.tag, f.definition, (f.id,), (page.number,), 0)
        # Multiple contact poles normally share a tag. Count only annotated ones.
        if f.definition in (200, 501, 502, 1000) or (
            f.definition == 201 and (f.value(20025) or f.value(20027))
        ):
            buckets[page.group, f.tag, f.definition].append((f, page))

    for (name, tag, definition), pairs in sorted(buckets.items()):
        ids = tuple(f.id for f, _ in pairs)
        numbers = tuple(page.number for _, page in pairs)
        if len(ids) > 1:
            yield Finding("repeated-tag", name, tag, definition, ids, numbers)
        if definition == 201 and (name, tag, 200) not in buckets:
            yield Finding("no-matching-coil", name, tag, definition, ids, numbers)
