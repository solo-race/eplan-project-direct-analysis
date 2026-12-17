"""Logical records. IDs are scoped to one table and one project revision."""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Property:
    key: int
    index: int
    value: str


@dataclass(frozen=True, slots=True)
class Page:
    id: int
    number: str
    group: str
    properties: tuple[Property, ...]


@dataclass(frozen=True, slots=True)
class Function:
    id: int
    page_id: int
    kind: int
    definition: int
    tag: str
    x: float | None
    y: float | None
    designation: tuple[Property, ...]
    properties: tuple[Property, ...]

    def value(self, key: int, index: int = 0) -> str | None:
        return next((p.value for p in self.properties if (p.key, p.index) == (key, index)), None)


@dataclass(frozen=True, slots=True)
class Text:
    id: int  # Instance ID
    page_id: int
    x: float | None
    y: float | None
    raw: str


@dataclass(frozen=True, slots=True)
class Endpoint:
    kind: int
    object_id: int
    port: int  # internal index, not the printed terminal number
    label: str | None


@dataclass(frozen=True, slots=True)
class Connection:
    id: int
    page_id: int
    a: Endpoint
    b: Endpoint


@dataclass(slots=True)
class Project:
    pages: dict[int, Page]
    functions: dict[int, Function]
    texts: dict[int, Text]
    connections: dict[int, Connection]
    _links: dict[int, list[tuple[int, int]]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for link in self.connections.values():
            for end in (link.a, link.b):
                if end.kind == 17:
                    self._links.setdefault(end.object_id, []).append((link.id, end.port))

    def find(self, tag: str, *, group: str | None = None) -> list[Function]:
        """Match all occurrences, including auxiliary symbols and repeated designations."""
        return [
            f
            for f in self.functions.values()
            if f.tag == tag
            and (
                group is None or (f.page_id in self.pages and self.pages[f.page_id].group == group)
            )
        ]

    def ports(self, function_id: int) -> frozenset[int]:
        """Distinct port indices referenced by connection records, including unnamed ends."""
        if function_id not in self.functions:
            raise KeyError(function_id)
        return frozenset(port for _, port in self._links.get(function_id, ()))

    def links(self, function_id: int) -> list[Connection]:
        if function_id not in self.functions:
            raise KeyError(function_id)
        ids = dict.fromkeys(key for key, _ in self._links.get(function_id, ()))
        return [self.connections[key] for key in ids]

    def nearby(self, function_id: int, *, dx: float, dy: float) -> list[Text]:
        """Return same-page text candidates in a rectangle without inferring ownership."""
        f = self.functions[function_id]
        if f.x is None or f.y is None:
            return []
        return [
            text
            for text in self.texts.values()
            if text.page_id == f.page_id
            and text.x is not None
            and text.y is not None
            and abs(text.x - f.x) <= dx
            and abs(text.y - f.y) <= dy
        ]
