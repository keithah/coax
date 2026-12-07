"""Guide matching rules: filler titles (a channel's own name or a placeholder standing in for a program), the
Channels DVR station a stream without a guide may borrow a schedule from, and whether two airings from different
sources are the same one. A wrong schedule is worse than none: unclear evidence is no match.

Pure functions: nothing here reads a file, the config store or the network."""

import collections
import functools
import re
import unicodedata

from app import backups
from app.guide import events, gracenote

_AMPM = r"[ap]\.?m\.?"
# After "@" a bare hour is a time; after a dash, or alone, it needs a colon or am/pm ("Survivor - 12" is a title).
_TIME_TAIL = re.compile(
    rf"(?:\s*@\s*\d{{1,2}}(?::\d{{2}})?\s*(?:{_AMPM})?"
    rf"|\s*[\-\u2013]\s*(?:\d{{1,2}}:\d{{2}}\s*(?:{_AMPM})?|\d{{1,2}}\s*{_AMPM})"
    rf"|\s+\d{{1,2}}:\d{{2}}\s*(?:{_AMPM})?"
    rf"|\s+\d{{1,2}}\s*{_AMPM})\s*$", re.IGNORECASE)
_PLACEHOLDERS = ("no event scheduled", "no game today")
_UP_NEXT = "up next: "


@functools.lru_cache(maxsize=8192)
def _compact_region(name):
    d = backups.describe(name)
    return d["compact"], d["region"]


def name_keys(names):
    """The (compact, region) pair of each channel name, computed once per channel."""
    return frozenset(k for k in (_compact_region(n) for n in names if n) if k[0])


def is_filler_keys(title, keys):
    """is_filler with the channel's names already reduced by name_keys."""
    text = (title or "").strip()
    low = text.lower()
    if not low:
        return False
    if low in _PLACEHOLDERS or low.startswith(_UP_NEXT):
        return True
    if not keys:
        return False
    return _compact_region(_TIME_TAIL.sub("", text).strip()) in keys


def is_filler(title, names):
    return is_filler_keys(title, name_keys(names))


# Countries
# ----------------------------------------------------------------------

# ISO 3166-1: alpha-2, alpha-3, then the English names a group may start with. "The" is ignored, "&" is "and", and
# "Saint" is also read as "St".
COUNTRIES = """
AD AND Andorra
AE ARE United Arab Emirates/UAE
AF AFG Afghanistan
AG ATG Antigua and Barbuda/Antigua
AI AIA Anguilla
AL ALB Albania
AM ARM Armenia
AO AGO Angola
AQ ATA Antarctica
AR ARG Argentina
AS ASM American Samoa
AT AUT Austria
AU AUS Australia
AW ABW Aruba
AX ALA Aland Islands/Aland
AZ AZE Azerbaijan
BA BIH Bosnia and Herzegovina/Bosnia
BB BRB Barbados
BD BGD Bangladesh
BE BEL Belgium
BF BFA Burkina Faso
BG BGR Bulgaria
BH BHR Bahrain
BI BDI Burundi
BJ BEN Benin
BL BLM Saint Barthelemy/Saint Barts
BM BMU Bermuda
BN BRN Brunei Darussalam/Brunei
BO BOL Bolivia
BQ BES Bonaire, Sint Eustatius and Saba/Bonaire/Caribbean Netherlands
BR BRA Brazil
BS BHS Bahamas
BT BTN Bhutan
BV BVT Bouvet Island
BW BWA Botswana
BY BLR Belarus
BZ BLZ Belize
CA CAN Canada
CC CCK Cocos (Keeling) Islands/Cocos Islands/Keeling Islands
CD COD Congo (the Democratic Republic of the)/Democratic Republic of the Congo/DR Congo/DRC
CF CAF Central African Republic
CG COG Congo/Republic of the Congo
CH CHE Switzerland
CI CIV Cote d'Ivoire/Ivory Coast
CK COK Cook Islands
CL CHL Chile
CM CMR Cameroon
CN CHN China
CO COL Colombia
CR CRI Costa Rica
CU CUB Cuba
CV CPV Cabo Verde/Cape Verde
CW CUW Curacao
CX CXR Christmas Island
CY CYP Cyprus
CZ CZE Czechia/Czech Republic
DE DEU Germany
DJ DJI Djibouti
DK DNK Denmark
DM DMA Dominica
DO DOM Dominican Republic
DZ DZA Algeria
EC ECU Ecuador
EE EST Estonia
EG EGY Egypt
EH ESH Western Sahara
ER ERI Eritrea
ES ESP Spain
ET ETH Ethiopia
FI FIN Finland
FJ FJI Fiji
FK FLK Falkland Islands/Falklands
FM FSM Micronesia/Federated States of Micronesia
FO FRO Faroe Islands/Faroes
FR FRA France
GA GAB Gabon
GB GBR United Kingdom/Great Britain/Britain/England/Scotland/Wales/Northern Ireland
GD GRD Grenada
GE GEO Georgia
GF GUF French Guiana
GG GGY Guernsey
GH GHA Ghana
GI GIB Gibraltar
GL GRL Greenland
GM GMB Gambia
GN GIN Guinea
GP GLP Guadeloupe
GQ GNQ Equatorial Guinea
GR GRC Greece
GS SGS South Georgia and the South Sandwich Islands/South Georgia
GT GTM Guatemala
GU GUM Guam
GW GNB Guinea-Bissau
GY GUY Guyana
HK HKG Hong Kong
HM HMD Heard Island and McDonald Islands/Heard Island
HN HND Honduras
HR HRV Croatia
HT HTI Haiti
HU HUN Hungary
ID IDN Indonesia
IE IRL Ireland
IL ISR Israel
IM IMN Isle of Man
IN IND India
IO IOT British Indian Ocean Territory
IQ IRQ Iraq
IR IRN Iran
IS ISL Iceland
IT ITA Italy
JE JEY Jersey
JM JAM Jamaica
JO JOR Jordan
JP JPN Japan
KE KEN Kenya
KG KGZ Kyrgyzstan
KH KHM Cambodia
KI KIR Kiribati
KM COM Comoros
KN KNA Saint Kitts and Nevis/Saint Kitts
KP PRK Korea (the Democratic People's Republic of)/North Korea/Korea (North)
KR KOR Korea/South Korea/Republic of Korea
KW KWT Kuwait
KY CYM Cayman Islands
KZ KAZ Kazakhstan
LA LAO Lao People's Democratic Republic/Laos
LB LBN Lebanon
LC LCA Saint Lucia
LI LIE Liechtenstein
LK LKA Sri Lanka
LR LBR Liberia
LS LSO Lesotho
LT LTU Lithuania
LU LUX Luxembourg
LV LVA Latvia
LY LBY Libya
MA MAR Morocco
MC MCO Monaco
MD MDA Moldova/Republic of Moldova
ME MNE Montenegro
MF MAF Saint Martin
MG MDG Madagascar
MH MHL Marshall Islands
MK MKD North Macedonia/Macedonia
ML MLI Mali
MM MMR Myanmar/Burma
MN MNG Mongolia
MO MAC Macao/Macau
MP MNP Northern Mariana Islands
MQ MTQ Martinique
MR MRT Mauritania
MS MSR Montserrat
MT MLT Malta
MU MUS Mauritius
MV MDV Maldives
MW MWI Malawi
MX MEX Mexico
MY MYS Malaysia
MZ MOZ Mozambique
NA NAM Namibia
NC NCL New Caledonia
NE NER Niger
NF NFK Norfolk Island
NG NGA Nigeria
NI NIC Nicaragua
NL NLD Netherlands/Holland
NO NOR Norway
NP NPL Nepal
NR NRU Nauru
NU NIU Niue
NZ NZL New Zealand
OM OMN Oman
PA PAN Panama
PE PER Peru
PF PYF French Polynesia/Tahiti
PG PNG Papua New Guinea
PH PHL Philippines
PK PAK Pakistan
PL POL Poland
PM SPM Saint Pierre and Miquelon
PN PCN Pitcairn
PR PRI Puerto Rico
PS PSE Palestine/State of Palestine
PT PRT Portugal
PW PLW Palau
PY PRY Paraguay
QA QAT Qatar
RE REU Reunion
RO ROU Romania
RS SRB Serbia
RU RUS Russian Federation/Russia
RW RWA Rwanda
SA SAU Saudi Arabia
SB SLB Solomon Islands
SC SYC Seychelles
SD SDN Sudan
SE SWE Sweden
SG SGP Singapore
SH SHN Saint Helena
SI SVN Slovenia
SJ SJM Svalbard and Jan Mayen/Svalbard
SK SVK Slovakia
SL SLE Sierra Leone
SM SMR San Marino
SN SEN Senegal
SO SOM Somalia
SR SUR Suriname
SS SSD South Sudan
ST STP Sao Tome and Principe/Sao Tome
SV SLV El Salvador
SX SXM Sint Maarten
SY SYR Syrian Arab Republic/Syria
SZ SWZ Eswatini/Swaziland
TC TCA Turks and Caicos Islands/Turks and Caicos
TD TCD Chad
TF ATF French Southern Territories
TG TGO Togo
TH THA Thailand
TJ TJK Tajikistan
TK TKL Tokelau
TL TLS Timor-Leste/East Timor
TM TKM Turkmenistan
TN TUN Tunisia
TO TON Tonga
TR TUR Turkiye/Turkey
TT TTO Trinidad and Tobago/Trinidad
TV TUV Tuvalu
TW TWN Taiwan
TZ TZA Tanzania/United Republic of Tanzania
UA UKR Ukraine
UG UGA Uganda
UM UMI United States Minor Outlying Islands/US Minor Outlying Islands
US USA United States/United States of America
UY URY Uruguay
UZ UZB Uzbekistan
VA VAT Holy See/Vatican City/Vatican
VC VCT Saint Vincent and the Grenadines/Saint Vincent
VE VEN Venezuela
VG VGB Virgin Islands (British)/British Virgin Islands
VI VIR Virgin Islands (U.S.)/US Virgin Islands/Virgin Islands
VN VNM Viet Nam/Vietnam
VU VUT Vanuatu
WF WLF Wallis and Futuna
WS WSM Samoa
YE YEM Yemen
YT MYT Mayotte
ZA ZAF South Africa
ZM ZMB Zambia
ZW ZWE Zimbabwe
"""
# Codes that at the start of a name or group are television, the CW and the Big Ten Network, not Tuvalu, Curacao
# and Bhutan.
_NOT_MARKS = {"TV", "CW", "BTN"}
# Codes providers use that are not ISO 3166. Left out: ENG, SPA and other language tags, CHI and PHI (US teams), PAR.
_PROVIDER_CODES = {
    "UK": "GBR", "SCO": "GBR", "IRE": "IRL", "GER": "DEU", "NED": "NLD", "HOL": "NLD", "POR": "PRT", "SUI": "CHE",
    "DEN": "DNK", "GRE": "GRC", "CRO": "HRV", "BUL": "BGR", "ROM": "ROU", "SLO": "SVN", "KSA": "SAU", "UAE": "ARE",
    "ALG": "DZA", "RSA": "ZAF", "URU": "URY", "VIE": "VNM"}
# What country() gives for a mark that is a part of the world, not one country. Never an allowed country.
REGIONAL = "regional"
_REGIONAL_MARKS = ("EX-YU", "EXYU", "LATAM", "LATINO", "ARAB", "ARABIC", "AFR", "AFRICA", "NORDIC", "SCANDINAVIA")
_BAR = "|\u2502\u2503"
# "US: " or "US - " ("USA", "U.S" too) at the start, after any symbols (a flag).
_CODE_MARK = re.compile(rf"^[\W_]*([A-Z]\.?[A-Z]\.?(?:[A-Z]\.?)?|{'|'.join(_REGIONAL_MARKS)})"
                        r"(?:\s*:|\s+[-\u2013\u2014])\s*", re.I)
_BRACKET_MARK = re.compile(r"^[^\w\[]*\[([^\]]*)\]\s*")                        # "[US] ", "[GERMANY HD] "
_BAR_MARK = re.compile(rf"^[\W_]*([^{_BAR}]+)[{_BAR}]\s*")                      # "US| ", "|US| ", "UK VIP| "
_LONGEST_PREFIX = 20      # describe drops text this long before a bar; longer text is part of the name


def _fold(text):
    """The text without accents, and with superscripts and other styled letters as plain ones."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c))


def _other_script(text):
    """True when folded text has letters describe and events._key would drop, leaving only its digits."""
    return any(c.isalpha() and not c.isascii() for c in text)


def _country_words(text):
    text = _fold(text).upper().replace(".", "").replace("&", " AND ")
    return tuple(w for w in re.findall(r"[A-Z0-9]+", text) if w != "THE")


def _country_tables():
    codes = dict(_PROVIDER_CODES)
    names = {_country_words(mark): REGIONAL for mark in _REGIONAL_MARKS}
    for line in COUNTRIES.strip().splitlines():
        alpha2, alpha3, spellings = line.split(None, 2)
        codes[alpha2] = codes[alpha3] = alpha3
        for spelling in spellings.split("/"):
            words = _country_words(spelling)
            names[words] = names[tuple("ST" if w == "SAINT" else w for w in words)] = alpha3
    for code in _NOT_MARKS:
        del codes[code]
    return codes, names


_CODES, _NAMES = _country_tables()
_LONGEST_NAME = max(map(len, _NAMES))


@functools.lru_cache(maxsize=4096)
def _group_country(group):
    words = _country_words(group)
    for n in range(min(len(words), _LONGEST_NAME), 0, -1):     # "Dominican Republic", "Guinea-Bissau" before "Guinea"
        if words[:n] in _NAMES:
            return _NAMES[words[:n]]
    return _CODES.get(words[0]) if words else None


def _split_mark(text):
    """(country or None, the rest) of a folded name."""
    m = _CODE_MARK.match(text)
    found = _group_country(m.group(1)) if m else None
    if found:
        return found, text[m.end():]
    for pattern in (_BRACKET_MARK, _BAR_MARK):
        m = pattern.match(text)
        found = _group_country(m.group(1)) if m else None
        if found:
            return found, text[m.end():] if len(m.group(1)) <= _LONGEST_PREFIX else text
    return None, text


def country(name, group):
    """The alpha-3 code of the country a stream's name, or else its group, is marked with; None without a mark.
    A mark for several countries (EX-YU, LATAM, ARABIC) gives REGIONAL, which is no ISO code and never in the
    allowed set, so such a stream matches nothing by name or call sign."""
    return _read(name or "").country or _group_country(group or "")


def regions(config):
    """The countries of the Auto-match regions, the United States when none is set."""
    found = (config.get("gracenote") or {}).get("regions") or []
    return {str(r["country"]).strip().upper() for r in found if r.get("country")} or {"USA"}


# Channel names
# ----------------------------------------------------------------------

# Broadcast networks: the name alone, or with only a channel number ("FOX 5"), is another station in every city.
# Compared with describe's compact name, which has no "Network" or "TV" ("My Network TV" is "MY").
_NETWORK = re.compile(r"(?:ABC|CBS|NBC|FOX|PBS|CW|MY|MYTV|MYNETWORK|MYNETWORKTV|ION|TELEMUNDO|UNIVISION|UNIMAS)"
                      r"(?:TELEVISION)?\d*")
# US and Canadian broadcast stations: the call sign alone says which station it is.
_BROADCAST = re.compile(r"[KW][A-Z]{2,3}|C[BFHIJK][A-Z]{2}")
# "WJZDT" and "WJZ-DT", but not "MTV" or "HGTV".
_SUFFIX = re.compile(rf"({_BROADCAST.pattern}|.+-)(?:DT|TV|CD|LD)(\d*)")
# Words with the shape of a call sign that are feeds, leagues or topics.
_NOT_CALLS = backups.QUALITY | set(backups.REGIONS) | {
    "KBO", "KHL", "KIDS", "WBC", "WHL", "WNBA", "WPT", "WSL", "WSOP", "WTA", "WWE"}

_Name = collections.namedtuple("_Name", "country call key compact feed")


def _numbered(call, digits):
    """A digit of 2 or more is a subchannel, with programs of its own: "WJZ-DT2" is "WJZ-2"."""
    return f"{call}-{int(digits)}" if int(digits or 1) > 1 else call


def _call(text):
    """A call sign as it is compared: "WJZ-TV", "WJZDT", "WJZDT1" and "WJZHD" are "WJZ", "WJZDT2" is "WJZ-2".
    Empty for a network's name."""
    call = re.sub(r"(?<=..)-?HD$", "", (text or "").strip().upper())
    m = _SUFFIX.fullmatch(call)
    call = _numbered(m.group(1).rstrip("-"), m.group(2)) if m else call
    return "" if _NETWORK.fullmatch(call) else call


def _is_broadcast(call):
    return bool(_BROADCAST.fullmatch(re.sub(r"-\d+$", "", call)))


def _call_in(text, code):
    """The broadcast call sign in a name, or "". code is the one describe found in parentheses. Any other code
    ("MLB", "SPANISH", "USA") is part of the name."""
    for found in (code, gracenote.explicit_callsign(text)):
        call = _call(found)
        if not _is_broadcast(call) or call in _NOT_CALLS or call in _CODES:
            continue
        # Both leave out what follows a hyphen, and with it the subchannel.
        m = re.search(rf"\b{call}-[A-Z]*(\d+)\b", text.upper())
        return _numbered(call, m.group(1)) if m else call
    return ""


@functools.lru_cache(maxsize=65536)
def _read(name):
    """What a channel name says: its country mark, its call sign, and its name by backups.describe, with an empty
    compact when that does not identify a channel (a bare network, no letters, another script)."""
    mark, rest = _split_mark(_fold(name))
    d = backups.describe(rest)
    compact = "" if _NETWORK.fullmatch(d["compact"]) or _other_script(rest) else d["compact"]
    # describe keeps one region word and drops the others: without them "Comedy Central East" is "Comedy TV".
    dropped = {backups.REGIONS[w] for w in d["words"] if w in backups.REGIONS} - {"EAST"}
    return _Name(mark, _call_in(rest, d["code"]), d["key"], compact, (d["region"], *sorted(dropped)))


def channel_key(name, group, allowed):
    """A key equal for two names of one channel. None for a country not allowed and for a name that does not
    say which channel it is, such as a bare network."""
    marked = country(name, group)
    if marked and marked not in allowed:
        return None
    n = _read(name or "")
    if n.call:
        return "call", n.call
    return ("name", n.compact, n.feed) if n.compact else None


class Stations:
    """The Gracenote stations of the Channels DVR channels, to look up the one a stream carries."""

    def __init__(self, channels):
        self._ids = set()
        self._calls = collections.defaultdict(set)          # call sign: station ids
        self._names = collections.defaultdict(set)          # (key or compact, feed): station ids
        self._feeds = collections.defaultdict(set)          # station id: feeds of its channels' names
        self._countries = collections.defaultdict(set)      # station id: country marks of its channels' names
        for ch in channels:
            station = str(ch.get("station") or "").strip()
            if not station:
                continue
            n = _read(ch.get("name") or "")
            self._ids.add(station)
            self._feeds[station].add(n.feed)
            if n.country:
                self._countries[station].add(n.country)
            call = _call(ch.get("call_sign")) or n.call
            if call:
                self._calls[call].add(station)
            if n.compact:
                self._names[n.key, n.feed].add(station)
                self._names[n.compact, n.feed].add(station)

    def find(self, name, group="", station_id="", call_sign="", allowed=frozenset({"USA"})):
        """(station id, "id" or "name") of the one station this stream can be, else None. "name" covers the call
        sign too: both are guesses the page labels."""
        station = str(station_id or "").strip()
        if station in self._ids:
            return station, "id"
        marked = country(name, group)
        if marked and marked not in allowed:
            return None
        countries = {marked} if marked else allowed
        n = _read(name or "")
        given = _call(call_sign)
        if given and n.call and given != n.call:
            return None
        call = given or n.call
        found = self._calls.get(call) if call else None
        if found:
            # A cable channel's West feed can be given its East call sign. In a broadcast station's name the word
            # is a place ("West Palm Beach").
            return self._only(found, countries, None if _is_broadcast(call) else n.feed)
        if n.call or not n.compact:
            return None
        return self._only(self._names.get((n.key, n.feed), set()) | self._names.get((n.compact, n.feed), set()),
                          countries)

    def _only(self, found, countries, feed=None):
        if len(found) != 1:
            return None
        station = next(iter(found))
        marks = self._countries.get(station)
        if (marks and marks.isdisjoint(countries)) or (feed and feed not in self._feeds[station]):
            return None
        return station, "name"


# Airings
# ----------------------------------------------------------------------

START_SLACK = 300     # seconds two sources may differ on one airing's start


@functools.lru_cache(maxsize=32768)
def _plain(text):
    """A title without case, accents and punctuation, in any script."""
    text = re.sub(r"['\u2018\u2019`]", "", _fold(text).casefold())
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


@functools.lru_cache(maxsize=8192)
def _same_matchup(a, b):
    """Two subtitles name the same two teams. Level 1 of _same_game includes level 0."""
    if _other_script(_fold(a)) or _other_script(_fold(b)):
        return False
    return events._same_game(events._sides(a), [(team,) for team in events._sides(b)], level=1)


def same_airing(a, b):
    """Two airings (start, title, subtitle, program_id, station, channel_key) from different sources are one."""
    if abs(a.start - b.start) > START_SLACK:
        return False
    if a.program_id and a.program_id == b.program_id:
        return True
    title = _plain(a.title or "")
    if not title or title != _plain(b.title or ""):
        return False
    subtitle, other = _plain(a.subtitle or ""), _plain(b.subtitle or "")
    if subtitle and other and (subtitle == other or _same_matchup(a.subtitle, b.subtitle)):
        return True
    if a.station and b.station:
        return a.station == b.station
    return a.channel_key is not None and a.channel_key == b.channel_key
