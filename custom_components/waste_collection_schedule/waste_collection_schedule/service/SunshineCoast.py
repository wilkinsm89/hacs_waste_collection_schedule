"""Sunshine Coast's public street API and currently published Nuxt widget."""

import datetime
import re
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from waste_collection_schedule import recurrence, retrievers
from waste_collection_schedule.exceptions import (
    SourceArgAmbiguousWithSuggestions,
    SourceArgumentNotFoundWithSuggestions,
)
from waste_collection_schedule.parsers import Parser
from waste_collection_schedule.preprocessors import Schedule

STREET_TYPE_ABBREVIATIONS = {
    "avenue": "ave",
    "boulevard": "bvd",
    "circuit": "cct",
    "close": "cl",
    "court": "ct",
    "crescent": "cres",
    "drive": "dr",
    "esplanade": "esp",
    "highway": "hwy",
    "parade": "pde",
    "place": "pl",
    "road": "rd",
    "street": "st",
    "terrace": "tce",
}

_HOUSE_NUMBER = re.compile("^\\d+[a-z]?(?:\\s*[-/]\\s*\\d+[a-z]?)?\\s+", re.IGNORECASE)
_SINGLE_HOUSE_NUMBER = re.compile(
    "^(?:\\d+[a-z]?\\s*/\\s*)?(\\d+)[a-z]?\\s+", re.IGNORECASE
)
_PARITY_RULE = re.compile(
    r"(?:all |only )?(even|odd|even and odd|odd and even)(?: numbers?)?"
    r"(?: (?:from )?(\d+) to (\d+))?"
)
_ONLY_RULE = re.compile(r"(?:number|no\.?) (\d+) only")
_EXCEPT_RULE = re.compile(r"except (?:number|no\.?) (\d+)")


def split_locality(street_name: str) -> tuple[str, str | None]:
    """Split a "<street>, <suburb>" string into its two parts."""
    street, _, locality = street_name.partition(",")
    return (street.strip(), locality.strip() or None)


def query_candidates(street_name: str) -> list[str]:
    """Return the API queries to try for a user-supplied street name.

    Users copy the address from the council's page, so the street name can carry
    a house number, a suburb, or a spelled-out street type. None of those match
    the API, which searches its abbreviated street names for a substring.
    """
    street = _HOUSE_NUMBER.sub("", split_locality(street_name)[0], count=1).strip()
    street = " ".join(street.split())
    candidates = [street]
    words = street.split()
    if words:
        last = words[-1].lower()
        abbreviated = STREET_TYPE_ABBREVIATIONS.get(last)
        if abbreviated:
            candidates.append(" ".join([*words[:-1], abbreviated]))
        if len(words) > 1 and (
            abbreviated or last in STREET_TYPE_ABBREVIATIONS.values()
        ):
            candidates.append(" ".join(words[:-1]))
    ordered: list[str] = []
    for candidate in candidates:
        if candidate and candidate.casefold() not in {o.casefold() for o in ordered}:
            ordered.append(candidate)
    return ordered


def house_number_of(value) -> int | None:
    """Return the street number of a house number such as "12", "12A" or "3/12"."""
    match = re.match(r"\s*(?:\d+[a-z]?\s*/\s*)?(\d+)", str(value or ""), re.I)
    return int(match[1]) if match else None


def house_number_from_street(street_name: str) -> int | None:
    """Return a single house number copied in front of the street, if any."""
    match = _SINGLE_HOUSE_NUMBER.match(split_locality(street_name)[0])
    return int(match[1]) if match else None


def covers_house_number(instructions: str, number: int) -> bool | None:
    """Say whether a record's instructions cover a house number.

    The council splits some streets by house number and describes each part in
    free text: "All even numbers", "Only Odd from #1 to #41", "All even and odd
    from #65 to #221", "Number 349 only", "Except number 349". Returns None for
    anything else, such as "North of 167 Kiamba Rd is Monday".
    """
    text = " ".join(instructions.casefold().replace("#", " ").split())
    if match := _ONLY_RULE.fullmatch(text):
        return number == int(match[1])
    if match := _EXCEPT_RULE.fullmatch(text):
        return number != int(match[1])
    match = _PARITY_RULE.fullmatch(text)
    if not match:
        return None
    if match[1] in ("even", "odd") and number % 2 != (match[1] == "odd"):
        return False
    return not match[2] or int(match[2]) <= number <= int(match[3])


def select_by_house_number(matches: list[dict], number: int | None) -> list[dict]:
    """Keep the one record whose instructions cover the house number, if any."""
    if number is None:
        return matches
    covered = [
        r for r in matches if covers_house_number(r.get("instructions") or "", number)
    ]
    return covered if len(covered) == 1 else matches


class CalendarRetriever:
    # Only cache a winning asset URL, never dates or address data. A changed
    # page's hashed preload set invalidates it; the widget is fetched each time.

    def __init__(self, page, api):
        self.page = page
        self.api = api

    def __call__(self, source):
        page = retrievers.Request(self.page)(source)
        soup = BeautifulSoup(page.text, "html.parser")
        entry = {urljoin(page.url, str(s["src"])) for s in soup.select("script[src]")}
        urls = tuple(
            dict.fromkeys(
                urljoin(page.url, str(a["href"]))
                for a in soup.select("link[rel=modulepreload][href]")
                if str(a["href"]).endswith(".js")
                and urljoin(page.url, str(a["href"])) not in entry
            )
        )
        if not urls or len(urls) > 96:
            raise ValueError("Sunshine Coast widget preloads are missing or changed")
        cache = getattr(source.session, "_wcs_bin_widgets", {})
        cached = cache.get(urls)
        candidates = [cached] if cached else list(reversed(urls))
        widget = None
        for url in candidates:
            candidate = retrievers.Request(url)(source)
            if (
                '__name:"BinCollection"' in candidate.text
                and "/streets/" in candidate.text
            ):
                widget = candidate
                cache[urls] = url
                source.session._wcs_bin_widgets = cache
                break
        if widget is None:
            raise ValueError(
                "Could not identify the published Sunshine Coast bin widget"
            )
        response = retrievers.FirstMatchRetriever(
            candidates=lambda street_name, **_: query_candidates(street_name),
            url=lambda candidate, **_: (
                self.api + "/streets/" + quote(candidate, safe="")
            ),
            accept=lambda r: isinstance(r.json(), list) and bool(r.json()),
        )(source)
        return widget, response


class CalendarParser(Parser[list[Schedule]]):
    def __call__(self, responses, source=None):
        if source is None:
            raise ValueError("Street matching requires a source")
        widget, response = responses
        match = re.search(
            r'const [A-Za-z_$][\w$]*=[A-Za-z_$][\w$]*\(["\'](20\d{2}-\d{2}-\d{2})["\']\),[A-Za-z_$][\w$]*=.*?startOf\("week"\)\.diff',
            widget.text,
        )
        if not match:
            raise ValueError("Published Sunshine Coast cycle anchor is missing")
        anchor = datetime.date.fromisoformat(match[1])
        matches = response.json()
        if not isinstance(matches, list) or not matches:
            raise SourceArgumentNotFoundWithSuggestions(
                "street_name", source.params["street_name"], []
            )
        locality = (
            source.params.get("locality")
            or split_locality(source.params["street_name"])[1]
        )
        if locality:
            selected = [
                r
                for r in matches
                if r.get("locality", "").casefold() == locality.casefold()
            ]
            if not selected:
                raise SourceArgumentNotFoundWithSuggestions(
                    "locality", locality, sorted({r["locality"] for r in matches})
                )
            matches = selected
        if len(matches) > 1:
            number = house_number_of(source.params.get("house_number"))
            if number is None:
                number = house_number_from_street(source.params["street_name"])
            matches = select_by_house_number(matches, number)
        if (
            len(matches) > 1
            and len({(r["street"], r["locality"]) for r in matches}) == 1
        ):
            raise SourceArgAmbiguousWithSuggestions(
                "house_number",
                source.params.get("house_number"),
                sorted(r.get("instructions") or "" for r in matches),
            )
        if len(matches) > 1:
            raise SourceArgAmbiguousWithSuggestions(
                "street_name",
                source.params["street_name"],
                sorted(f"{r['street']}, {r['locality']}" for r in matches),
            )
        data = matches[0]
        weekday = recurrence.weekday(data["day"])
        if weekday is None or weekday > 4 or str(data["week"]) not in ("1", "2"):
            raise ValueError("Invalid Sunshine Coast weekday/week assignment")
        first = recurrence.next_weekday(
            weekday, on_or_after=anchor
        ) + datetime.timedelta(weeks=int(data["week"]) - 1)
        today = datetime.date.today()
        return [
            Schedule(
                "general", recurrence.next_weekday(weekday, on_or_after=today), count=10
            ),
            Schedule(
                "recycling", first, step=recurrence.FORTNIGHTLY, count=10, anchor=True
            ),
            Schedule(
                "garden",
                first + recurrence.WEEKLY,
                step=recurrence.FORTNIGHTLY,
                count=10,
                anchor=True,
            ),
        ]
