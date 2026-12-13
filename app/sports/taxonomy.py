"""The fixed sport labels of the Sports page, and how each source's sport names and league names map onto them.

Labels are fixed (docs/superpowers/specs/2026-12-11-sports-design.md): association football is "Unamerican
Football" and "Soccer" is never a sport title. Every sport a source carries has a label; a source sport with no
label here (TheSportsDB's Gambling) maps to None and its games are left out.
"""

import re

SPORTS = (
    "American Football", "Unamerican Football", "Basketball", "Hockey", "Baseball", "Cricket", "Rugby League",
    "Rugby Union", "Australian Rules", "Tennis", "Golf", "Motorsport", "Combat", "Cycling", "Darts", "Snooker",
    "Handball", "Volleyball", "Kabaddi", "Lacrosse", "Field Hockey", "Water Polo", "Netball", "Gaelic Games",
    "Athletics", "Badminton", "Table Tennis", "Winter Sports", "Equestrian", "Gymnastics", "Shooting", "Climbing",
    "Water Sports", "Weightlifting", "Extreme Sports", "Esports", "Multi-sport",
)

SESSIONS = ("practice", "sprint", "qualifying", "race")     # a motorsport league follow's session filter (D6)

_ESPN = {   # ESPN sport slug (sports.core.api.espn.com/v2/sports) -> label
    "football": "American Football", "soccer": "Unamerican Football", "basketball": "Basketball",
    "hockey": "Hockey", "baseball": "Baseball", "cricket": "Cricket", "rugby-league": "Rugby League",
    "rugby": "Rugby Union", "australian-football": "Australian Rules", "tennis": "Tennis", "golf": "Golf",
    "racing": "Motorsport", "mma": "Combat", "boxing": "Combat", "cycling": "Cycling", "volleyball": "Volleyball",
    "handball": "Handball", "darts": "Darts", "snooker": "Snooker", "olympics": "Multi-sport",
    "lacrosse": "Lacrosse", "field-hockey": "Field Hockey", "water-polo": "Water Polo",
}

_SPORTSDB = {   # TheSportsDB strSport -> label
    "Soccer": "Unamerican Football", "American Football": "American Football", "Basketball": "Basketball",
    "Ice Hockey": "Hockey", "Baseball": "Baseball", "Cricket": "Cricket", "Rugby": "Rugby Union",
    "Rugby League": "Rugby League", "Rugby Union": "Rugby Union", "Australian Football": "Australian Rules",
    "Tennis": "Tennis", "Golf": "Golf", "Motorsport": "Motorsport", "Fighting": "Combat", "Cycling": "Cycling",
    "Darts": "Darts", "Snooker": "Snooker", "Handball": "Handball", "Volleyball": "Volleyball",
    "Kabaddi": "Kabaddi", "Multi Sports": "Multi-sport", "Lacrosse": "Lacrosse", "Field Hockey": "Field Hockey",
    "Netball": "Netball", "Gaelic": "Gaelic Games", "Athletics": "Athletics", "Badminton": "Badminton",
    "Table Tennis": "Table Tennis", "Skiing": "Winter Sports", "Skating": "Winter Sports",
    "Wintersports": "Winter Sports", "Equestrian": "Equestrian", "Gymnastics": "Gymnastics", "Shooting": "Shooting",
    "Climbing": "Climbing", "Watersports": "Water Sports", "Weightlifting": "Weightlifting",
    "Extreme Sports": "Extreme Sports", "ESports": "Esports",
}

# ESPN's league detail names a country only for national football leagues; these are the other national ones.
US = "United States"     # as TheSportsDB names it, so every source files a US league and its teams in one country
ESPN_COUNTRY = {
    "nfl": US, "college-football": US, "ufl": US, "xfl": US, "cfl": "Canada", "nba": US, "wnba": US,
    "nba-development": US, "mens-college-basketball": US, "womens-college-basketball": US, "nhl": US, "pwhl": US,
    "mens-college-hockey": US, "womens-college-hockey": US, "mlb": US, "college-baseball": US,
    "college-softball": US, "nascar-premier": US, "nascar-secondary": US, "nascar-truck": US, "irl": US,
    "mens-college-volleyball": US, "womens-college-volleyball": US, "afl": "Australia", "nbl": "Australia",
    "nba-summer-california": US, "nba-summer-golden-state": US, "nba-summer-las-vegas": US,
    "nba-summer-orlando": US, "nba-summer-sacramento": US, "nba-summer-utah": US, "champions-tour": US, "ntw": US,
    "pga": US, "tgl": US, "wtgl": US, "mexican-winter-league": "Mexico",
    "dominican-winter-league": "Dominican Republic", "puerto-rican-winter-league": "Puerto Rico",
    "venezuelan-winter-league": "Venezuela", "nll": US, "pll": US, "mens-college-lacrosse": US,
    "womens-college-lacrosse": US, "womens-college-field-hockey": US, "mens-college-water-polo": US,
    "womens-college-water-polo": US,
}

# An ESPN soccer slug starts with its country's code ("kor.1", "eng.fa", "usa.nwsl"): FIFA's trigram, or ESPN's own.
# The table wins over the country ESPN's league detail names, so one country has one spelling ("USA" there).
SOCCER_COUNTRY = {
    "alb": "Albania", "alg": "Algeria", "and": "Andorra", "ang": "Angola", "arg": "Argentina", "arm": "Armenia",
    "aus": "Australia", "aut": "Austria", "aze": "Azerbaijan", "bah": "Bahamas", "ban": "Bangladesh",
    "bel": "Belgium", "bhr": "Bahrain", "bih": "Bosnia and Herzegovina", "blr": "Belarus", "bol": "Bolivia",
    "bra": "Brazil", "bul": "Bulgaria", "can": "Canada", "chi": "Chile", "chn": "China", "civ": "Ivory Coast",
    "cmr": "Cameroon", "cod": "DR Congo", "col": "Colombia", "crc": "Costa Rica", "cro": "Croatia", "cub": "Cuba",
    "cyp": "Cyprus", "cze": "Czech Republic", "den": "Denmark", "dom": "Dominican Republic", "ecu": "Ecuador",
    "egy": "Egypt", "eng": "England", "esp": "Spain", "est": "Estonia", "eth": "Ethiopia", "fin": "Finland",
    "fra": "France", "fro": "Faroe Islands", "geo": "Georgia", "ger": "Germany", "gha": "Ghana", "gre": "Greece",
    "gua": "Guatemala", "hai": "Haiti", "hkg": "Hong Kong", "hon": "Honduras", "hun": "Hungary", "idn": "Indonesia",
    "ind": "India", "irl": "Ireland", "irn": "Iran", "irq": "Iraq", "isl": "Iceland", "isr": "Israel",
    "ita": "Italy", "jam": "Jamaica", "jor": "Jordan", "jpn": "Japan", "kaz": "Kazakhstan", "ken": "Kenya",
    "kor": "South Korea", "ksa": "Saudi Arabia", "kuw": "Kuwait", "lat": "Latvia", "ltu": "Lithuania",
    "lux": "Luxembourg", "mar": "Morocco", "mas": "Malaysia", "mys": "Malaysia", "mda": "Moldova",
    "mex": "Mexico", "mkd": "North Macedonia", "mli": "Mali", "mlt": "Malta", "mne": "Montenegro",
    "nca": "Nicaragua", "ned": "Netherlands", "nga": "Nigeria", "nir": "Northern Ireland", "nor": "Norway",
    "nzl": "New Zealand", "oma": "Oman", "pak": "Pakistan", "pan": "Panama", "par": "Paraguay", "per": "Peru",
    "phi": "Philippines", "pol": "Poland", "por": "Portugal", "pur": "Puerto Rico", "qat": "Qatar",
    "rou": "Romania", "rsa": "South Africa", "rus": "Russia", "sco": "Scotland", "sen": "Senegal",
    "sgp": "Singapore", "sin": "Singapore", "slv": "El Salvador", "srb": "Serbia", "sui": "Switzerland",
    "svk": "Slovakia", "svn": "Slovenia", "swe": "Sweden", "tha": "Thailand", "tri": "Trinidad and Tobago",
    "tun": "Tunisia", "tur": "Turkey", "uae": "United Arab Emirates", "uga": "Uganda", "ukr": "Ukraine",
    "uru": "Uruguay", "usa": US, "uzb": "Uzbekistan", "ven": "Venezuela", "vie": "Vietnam", "wal": "Wales",
    "zam": "Zambia", "zim": "Zimbabwe",
}
# Confederations, FIFA and ESPN's cross-border groups: the competition is international.
SOCCER_INTERNATIONAL = {"fifa", "uefa", "conmebol", "concacaf", "afc", "caf", "ofc", "aff", "global", "club",
                        "friendly", "nonfifa", "campeones"}

# Competitions whose name says no country, listed only by sources that give none (JustWatch) or give the venue's
# (TheSportsDB's teamless events): common._key of the name -> country.
NAMED_COUNTRY = {
    "k league 1": "South Korea", "k league 2": "South Korea", "laliga 2": "Spain", "primera federacion": "Spain",
    "2nd bundesliga": "Germany", "3 liga": "Germany", "women bundesliga": "Germany", "bbl pokal": "Germany",
    "serie a women": "Italy", "super lig": "Turkey", "lnb elite": "France",
    # wrestling promotions, whose events TheSportsDB files by venue (production, Dec 12, 2026)
    "wwe": US, "aew": US, "njpw": "Japan", "cmll": "Mexico", "caged steel": "United Kingdom",
    # a league of clubs of Scotland, England, Wales and Northern Ireland, played in all four
    "uk elite ice hockey league": "United Kingdom",
}

# Cricket: ESPN's cricket league ids are numbers that carry no country, and the header names none. A league whose
# name holds one of these (as whole words of common._key, so a sponsor or a season around it does not matter;
# the longest first) is that country's, even when its name reads as international ("International League T20").
CRICKET_COUNTRY = {
    "big bash league": "Australia", "wbbl": "Australia", "bbl": "Australia", "sheffield shield": "Australia",
    "marsh cup": "Australia", "marsh one day cup": "Australia", "metro bank one day cup": "England",
    "royal london one day cup": "England",
    "county championship": "England", "the hundred": "England", "t20 blast": "England", "vitality blast": "England",
    "indian premier league": "India", "ipl": "India", "women s premier league": "India", "wpl": "India",
    "ranji trophy": "India", "vijay hazare": "India", "syed mushtaq ali": "India", "duleep": "India",
    "irani cup": "India", "indian street premier league": "India",
    "pakistan super league": "Pakistan", "psl": "Pakistan", "bangladesh premier league": "Bangladesh",
    "bpl": "Bangladesh", "caribbean premier league": "West Indies", "cpl": "West Indies",
    "lanka premier league": "Sri Lanka", "sa20": "South Africa", "csa 3 day series": "South Africa",
    "csa 4 day series": "South Africa", "csa women pro50 series": "South Africa", "csa": "South Africa",
    "super smash": "New Zealand", "plunket shield": "New Zealand", "ford trophy": "New Zealand",
    "new zealand cricket": "New Zealand", "logan cup": "Zimbabwe",
    "hong kong women s all stars": "Hong Kong",
    "prime minister cup women s national cricket tournament": "Nepal", "nepal premier league": "Nepal",
    "international league t20": "United Arab Emirates", "ilt20": "United Arab Emirates",
}

# A country as a league name starts with it: its name or its adjective (common._key form -> country).
_ADJECTIVE = {
    "english": "England", "scottish": "Scotland", "welsh": "Wales", "irish": "Ireland", "french": "France",
    "german": "Germany", "spanish": "Spain", "italian": "Italy", "portuguese": "Portugal", "dutch": "Netherlands",
    "belgian": "Belgium", "swiss": "Switzerland", "austrian": "Austria", "danish": "Denmark", "swedish": "Sweden",
    "norwegian": "Norway", "finnish": "Finland", "icelandic": "Iceland", "polish": "Poland", "czech": "Czech Republic",
    "slovak": "Slovakia", "slovenian": "Slovenia", "hungarian": "Hungary", "romanian": "Romania",
    "bulgarian": "Bulgaria", "croatian": "Croatia", "serbian": "Serbia", "greek": "Greece", "turkish": "Turkey",
    "russian": "Russia", "ukrainian": "Ukraine", "israeli": "Israel", "saudi": "Saudi Arabia", "emirati": "United Arab Emirates",
    "uae": "United Arab Emirates", "qatari": "Qatar", "iranian": "Iran", "egyptian": "Egypt", "moroccan": "Morocco",
    "nigerian": "Nigeria", "kenyan": "Kenya", "south african": "South Africa", "zimbabwean": "Zimbabwe",
    "indian": "India", "pakistani": "Pakistan", "bangladeshi": "Bangladesh", "sri lankan": "Sri Lanka",
    "nepalese": "Nepal", "nepali": "Nepal", "afghan": "Afghanistan", "chinese": "China", "japanese": "Japan",
    "korean": "South Korea", "korea": "South Korea", "thai": "Thailand", "malaysian": "Malaysia",
    "indonesian": "Indonesia", "vietnamese": "Vietnam", "filipino": "Philippines", "australian": "Australia",
    "canadian": "Canada", "mexican": "Mexico", "brazilian": "Brazil", "argentine": "Argentina",
    "argentinian": "Argentina", "chilean": "Chile", "colombian": "Colombia", "peruvian": "Peru",
    "uruguayan": "Uruguay", "chinese taipei": "Taiwan", "sri lanka": "Sri Lanka", "nepal": "Nepal",
    "afghanistan": "Afghanistan", "namibia": "Namibia", "west indies": "West Indies", "taiwan": "Taiwan",
    "fiji": "Fiji", "samoa": "Samoa", "tonga": "Tonga", "papua new guinea": "Papua New Guinea",
}
# Georgia is also a US state and Jordan a name: never read from a league name.
_LEADING = {**{c.lower(): c for c in SOCCER_COUNTRY.values() if c not in ("Georgia", "Jordan")}, **_ADJECTIVE}
_NATIONAL_TEAMS = re.compile(r"\b(?:tour of|v|vs|tri)\b")


def cricket_country(key):
    """The country of a cricket league from CRICKET_COUNTRY (key: common._key of its name), else ""."""
    text = " %s " % key
    return next((CRICKET_COUNTRY[k] for k in sorted(CRICKET_COUNTRY, key=len, reverse=True)
                 if " %s " % k in text), "")


def _lead(words):
    """(country, how many words) a list of words starts with, the longest name first, else ("", 0)."""
    return next(((_LEADING[" ".join(words[:n])], n) for n in (3, 2, 1) if " ".join(words[:n]) in _LEADING), ("", 0))


def leading_country(key):
    """The country a league name starts with, by name or adjective ("New Zealand Cricket Women's One Day
    Competition", "Indian Street Premier League", "Hong Kong ..."; key: common._key of the name), in any sport.
    "" for a competition of national teams: one that names a second country ("New Zealand in Australia"), a tour
    or a "v". The caller leaves out the names league_kind calls international."""
    words = key.split()
    country, n = _lead(words)
    if not country or _NATIONAL_TEAMS.search(key) or any(_lead(words[i:])[0] for i in range(n, len(words))):
        return ""
    return country


def espn_country(league_id):
    """The country of an ESPN league id ('soccer/kor.1', 'basketball/nba-summer-utah'): a name, "" for an
    international competition, None when the id does not say."""
    sport, _, slug = str(league_id or "").partition("/")
    if sport == "soccer":
        code = slug.split(".", 1)[0]
        return "" if code in SOCCER_INTERNATIONAL else SOCCER_COUNTRY.get(code)
    return ESPN_COUNTRY.get(slug)


def sport_of(source, key):
    """The fixed label of a source's sport name ("espn": a sport slug, "thesportsdb": strSport), or None."""
    return (_ESPN if source == "espn" else _SPORTSDB if source == "thesportsdb" else {}).get(key)


# International is checked first: "UEFA Champions League" and "FIFA World Cup" are not a league or a domestic cup.
_INTERNATIONAL = re.compile(
    r"\b(uefa|fifa|concacaf|conmebol|afc|caf|ofc|world cup|international|nations|olympic|commonwealth games|"
    r"euro \d{4}|euros|copa am[eé]rica|asian cup|africa cup|gold cup|ashes|tour of|t20i|odi|test series|"
    r"davis cup|billie jean king cup|ryder cup|solheim cup|world athletics|americas|champions league)\b", re.I)
_CUP = re.compile(r"\b(cup|copa|coppa|coupe|pokal|ta[cç]a|trophy|troph[eé]e|shield|super ?cup|supercopa|"
                  r"supercoppa|supercup)\b", re.I)


def league_kind(name, national=False):
    """'international', 'cup' or 'league' for a competition name; never 'international' for a national one."""
    name = name or ""
    if not national and _INTERNATIONAL.search(name):
        return "international"
    return "cup" if _CUP.search(name) else "league"
