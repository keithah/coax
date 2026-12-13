"""The region of each country the sports index files under, for the Sports page's filter. An international
competition (no country) is "International"; a country not in the table is "Other" (logged once)."""

import logging

log = logging.getLogger("coax.sports.regions")

REGIONS = ("North America", "South America", "Europe", "Africa", "Middle East", "Asia", "Oceania", "International",
           "Other")

_TABLE = {
    "North America": "Bahamas Canada Costa_Rica Cuba Dominican_Republic El_Salvador Guatemala Haiti Honduras Jamaica "
                     "Mexico Nicaragua Panama Puerto_Rico Trinidad_and_Tobago United_States West_Indies",
    "South America": "Argentina Bolivia Brazil Chile Colombia Ecuador Paraguay Peru Uruguay Venezuela",
    "Europe": "Albania Andorra Armenia Austria Azerbaijan Belarus Belgium Bosnia_and_Herzegovina Bulgaria Croatia "
              "Cyprus Czech_Republic Denmark England Estonia Faroe_Islands Finland France Georgia Germany Greece "
              "Hungary Iceland Ireland Italy Latvia Lithuania Luxembourg Malta Moldova Montenegro Netherlands "
              "North_Macedonia Northern_Ireland Norway Poland Portugal Romania Russia Scotland Serbia Slovakia "
              "Slovenia Spain Sweden Switzerland Turkey Ukraine Wales",
    "Africa": "Algeria Angola Cameroon DR_Congo Egypt Ethiopia Ghana Ivory_Coast Kenya Mali Morocco Namibia Nigeria "
              "Senegal South_Africa Tunisia Uganda Zambia Zimbabwe",
    "Middle East": "Bahrain Iran Iraq Israel Jordan Kuwait Oman Qatar Saudi_Arabia United_Arab_Emirates",
    "Asia": "Afghanistan Bangladesh China Hong_Kong India Indonesia Japan Kazakhstan Malaysia Nepal Pakistan "
            "Philippines Singapore South_Korea Sri_Lanka Taiwan Thailand Uzbekistan Vietnam",
    "Oceania": "Australia Fiji New_Zealand Papua_New_Guinea Samoa Tonga",
}
REGION = {c.replace("_", " "): r for r, cs in _TABLE.items() for c in cs.split()}
_told = set()


def region(country):
    """The region of a country name as the index files it ("" is an international competition)."""
    if not country:
        return "International"
    found = REGION.get(country)
    if found is None:
        if country not in _told:
            _told.add(country)
            log.info("sports filter: no region for %s, listed under Other", country)
        return "Other"
    return found
