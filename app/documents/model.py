"""What a customer document says. No layout here: template.html and document.css hold the only one."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class Cell:
    main: str = ""
    sub: list[str] = field(default_factory=list)
    lead: str = ""  # a bold start of the main line ("04:30")
    strong: bool = False
    logo: str | None = None  # data: URI of an airline logo
    badge: str | None = None  # the airline's two letters, when there is no logo
    mid: str = ""  # a second line in the main colour (quotations: "Lahore (LHE)")

    pairs: list[tuple[str, str]] = field(default_factory=list)  # "label: <b>value</b>" lines (baggage)

    def empty(self) -> bool:
        return not (self.main or self.lead or self.sub or self.logo or self.badge or self.mid or self.pairs)


@dataclass
class Column:
    label: str
    align: str = ""  # "", "c" or "r"
    width: str = ""  # "narrow" for the number column


@dataclass
class Section:
    columns: list[Column]
    rows: list[list[Cell]]
    heading: str | None = None
    banners: dict[int, str] = field(default_factory=dict)  # a full-width line before row N (a layover)
    tag: bool | None = None  # at the right of the heading: True "Refundable", False "Non-refundable", None nothing

    def trimmed(self) -> "Section":
        """Without the columns that have nothing in any row (a column with no data is not printed)."""
        keep = [i for i in range(len(self.columns)) if any(not row[i].empty() for row in self.rows)]
        return Section([self.columns[i] for i in keep], [[row[i] for i in keep] for row in self.rows], self.heading)


@dataclass
class Box:
    label: str
    value: str = ""
    lines: list[str] = field(default_factory=list)


@dataclass
class Brand:
    name: str
    tagline: str | None = None
    contacts: list[str] = field(default_factory=list)  # phone, email, website, office address: only what is filled in
    logo: str | None = None  # data: URI

    @property
    def footer(self) -> list[tuple[str, str]]:
        """(kind, value) of each contact, for its mark."""
        def kind(value: str) -> str:
            if value.lower().startswith(("http://", "https://", "www.")):
                return "website"
            if "@" in value and " " not in value:
                return "email"
            return "phone" if re.fullmatch(r"\+?[0-9][0-9 ()-]*", value) else "address"

        return [(kind(value), value) for value in self.contacts]


@dataclass
class Document:
    kind: str  # "QUOTATION", "INVOICE" or "FLIGHT ITINERARY"
    brand: Brand
    meta: list[list[tuple[str, str]]] = field(default_factory=list)  # header lines: [(label, value), ...]
    alert: str | None = None  # "This quotation has expired..."
    boxes: list[Box] = field(default_factory=list)  # the left box(es)
    side_boxes: list[Box] = field(default_factory=list)  # stacked on the right
    under_boxes: list[Box] = field(default_factory=list)  # a second row, half width (invoice: payment details)
    sections: list[Section] = field(default_factory=list)
    included: list[str] = field(default_factory=list)  # ticked inclusions
    included_notes: list[str] = field(default_factory=list)
    rows: list[tuple[str, str]] = field(default_factory=list)  # totals above the bar
    bar: tuple[str, str] | None = None
    after: list[tuple[str, str, bool]] = field(default_factory=list)  # totals under the bar: label, value, strong
    notes: list[tuple[str, list[str]]] = field(default_factory=list)  # headed paragraphs: (heading, lines)
    valid_until: str | None = None
    terms: list[str] = field(default_factory=list)
    terms_heading: str | None = None
    bullets: bool = False  # each line of the terms as a bullet
    stamp: str | None = None
    stamp_warning: bool = False
    title: str = ""  # the PDF's title
    style: str = ""  # an extra body class: "q" is the look of the owner's samples
    logo_only: bool = False  # the letterhead is the logo alone (the name only when there is no logo)
    prepared: tuple[str, str] | None = None  # "Prepared for" on one line: name, contact number
    total_label: str = ""
    prepared_label: str = "Prepared for"
    flow_footer: bool = False  # the footer follows the last text instead of sitting at the foot of the page (travelian#569)
    signature: str = ""  # under the footer's blue line
    prepared_right: tuple[str, str] | None = None  # at the end of that line: "Booked by", name
    band: list[tuple[str, str, bool]] = field(default_factory=list)  # the highlighted band: label, value, warning
    warning: tuple[str, str] | None = None  # under the band: bold words, then the rest
    paid_line: list[tuple[str, str]] = field(default_factory=list)  # under the bar: "Paid PKR 0 · Due PKR 5"
    standard_terms: list[str] = field(default_factory=list)  # printed when the sender has none
