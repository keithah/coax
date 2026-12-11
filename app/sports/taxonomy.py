"""The fixed sport labels of the Sports page, and how each source's sport names and league names map onto them.

Labels are fixed (docs/superpowers/specs/2026-12-11-sports-design.md): association football is "Unamerican
Football" and "Soccer" is never a sport title. A source sport with no label here (ESPN's field-hockey, lacrosse,
water-polo) maps to None and its games are left out.
"""

import re

SPORTS = (
    "American Football", "Unamerican Football", "Basketball", "Hockey", "Baseball", "Cricket", "Rugby League",
    "Rugby Union", "Australian Rules", "Tennis", "Golf", "Motorsport", "Combat", "Cycling", "Darts", "Snooker",
    "Handball", "Volleyball", "Kabaddi", "Multi-sport",
)

_ESPN = {   # ESPN sport slug (sports.core.api.espn.com/v2/sports) -> label
    "football": "American Football", "soccer": "Unamerican Football", "basketball": "Basketball",
    "hockey": "Hockey", "baseball": "Baseball", "cricket": "Cricket", "rugby-league": "Rugby League",
    "rugby": "Rugby Union", "australian-football": "Australian Rules", "tennis": "Tennis", "golf": "Golf",
    "racing": "Motorsport", "mma": "Combat", "boxing": "Combat", "cycling": "Cycling", "volleyball": "Volleyball",
    "handball": "Handball", "darts": "Darts", "snooker": "Snooker", "olympics": "Multi-sport",
}

_SPORTSDB = {   # TheSportsDB strSport -> label
    "Soccer": "Unamerican Football", "American Football": "American Football", "Basketball": "Basketball",
    "Ice Hockey": "Hockey", "Baseball": "Baseball", "Cricket": "Cricket", "Rugby": "Rugby Union",
    "Rugby League": "Rugby League", "Rugby Union": "Rugby Union", "Australian Football": "Australian Rules",
    "Tennis": "Tennis", "Golf": "Golf", "Motorsport": "Motorsport", "Fighting": "Combat", "Cycling": "Cycling",
    "Darts": "Darts", "Snooker": "Snooker", "Handball": "Handball", "Volleyball": "Volleyball",
    "Kabaddi": "Kabaddi", "Multi Sports": "Multi-sport",
}

# ESPN's league detail names a country only for national football leagues; these are the other national ones.
US = "United States"     # as TheSportsDB names it, so every source files a US league and its teams in one country
ESPN_COUNTRY = {
    "nfl": US, "college-football": US, "ufl": US, "xfl": US, "cfl": "Canada", "nba": US, "wnba": US,
    "nba-development": US, "mens-college-basketball": US, "womens-college-basketball": US, "nhl": US, "pwhl": US,
    "mens-college-hockey": US, "womens-college-hockey": US, "mlb": US, "college-baseball": US,
    "college-softball": US, "nascar-premier": US, "nascar-secondary": US, "nascar-truck": US, "irl": US,
    "mens-college-volleyball": US, "womens-college-volleyball": US, "afl": "Australia", "nbl": "Australia",
}


def sport_of(source, key):
    """The fixed label of a source's sport name ("espn": a sport slug, "thesportsdb": strSport), or None."""
    return (_ESPN if source == "espn" else _SPORTSDB if source == "thesportsdb" else {}).get(key)


# International is checked first: "UEFA Champions League" and "FIFA World Cup" are not a league or a domestic cup.
_INTERNATIONAL = re.compile(
    r"\b(uefa|fifa|concacaf|conmebol|afc|caf|ofc|world cup|international|nations|olympic|commonwealth games|"
    r"euro \d{4}|euros|copa am[eé]rica|asian cup|africa cup|gold cup|ashes|tour of|t20i|odi|test series|"
    r"davis cup|billie jean king cup|ryder cup|solheim cup)\b", re.I)
_CUP = re.compile(r"\b(cup|copa|coppa|coupe|pokal|ta[cç]a|trophy|troph[eé]e|shield|super ?cup|supercopa|"
                  r"supercoppa|supercup)\b", re.I)


def league_kind(name):
    """'international', 'cup' or 'league' for a competition name."""
    name = name or ""
    if _INTERNATIONAL.search(name):
        return "international"
    return "cup" if _CUP.search(name) else "league"
