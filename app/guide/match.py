"""Guide matching rules: filler titles (a channel's own name or a placeholder standing in for a program), the
Channels DVR station a stream without a guide may borrow a schedule from, and whether two airings from different
sources are the same one. A wrong schedule is worse than none: unclear evidence is no match.

Pure functions: nothing here reads a file, the config store or the network."""

import collections
import functools
import re
import unicodedata

from app import backups, guide
from app.guide import events, gracenote

_AMPM = r"[ap]\.?m\.?"
# After "@" a bare hour is a time; after a dash, or alone, it needs a colon or am/pm ("Survivor - 12" is a title).
_TIME_TAIL = re.compile(
    rf"(?:\s*@\s*\d{{1,2}}(?::\d{{2}})?\s*(?:{_AMPM})?"
    rf"|\s*[\-\u2013]\s*(?:\d{{1,2}}:\d{{2}}\s*(?:{_AMPM})?|\d{{1,2}}\s*{_AMPM})"
    rf"|\s+\d{{1,2}}:\d{{2}}\s*(?:{_AMPM})?"
    rf"|\s+\d{{1,2}}\s*{_AMPM})\s*$", re.IGNORECASE)
_PLACEHOLDERS = ("no event scheduled", "no game today")
# coax's own rows before an event: "3:00 PM PST / 6:00 PM EST: ..." (and "Up next: ..." in guides from before).
_BEFORE_EVENT = re.compile(r"^(?:up next: |(?:[a-z]{3} )?\d{1,2}:\d\d [ap]m [a-z]{2,5} / )", re.I)


@functools.lru_cache(maxsize=8192)
def _compact_region(name):
    d = backups.describe(name)
    return d["compact"], d["region"]


def name_keys(names):
    """The (compact, region) pair of each channel name, computed once per channel."""
    return frozenset(k for k in (_compact_region(n) for n in names if n) if k[0])


def _only_time(text):
    """"11:00 PM", "11PM - 12AM" """
    text, before = " " + text, None
    while text != before:
        before, text = text, _TIME_TAIL.sub("", text)
    return not text.strip()


_DESCRIBED = re.compile(r"[A-Z0-9]+")      # a word as backups.describe reads it


@functools.lru_cache(maxsize=4096)
def _starts(keys):
    """Every start of each compact name in keys."""
    return frozenset(compact[:i] for compact, _region in keys for i in range(1, len(compact) + 1))


def is_filler_keys(title, keys, subtitle=""):
    """The title stands in for a program: a placeholder, or the channel's own name without an episode name. A channel
    with a single show has its name as the title of every episode. `keys` are the channel's names reduced by
    name_keys."""
    text = (title or "").strip()
    low = text.lower()
    if not low:
        return False
    if low in _PLACEHOLDERS or _BEFORE_EVENT.match(low):
        return True
    if not keys:
        return False
    # Before describe, which is slow: its compact name starts with the first word it keeps, one of the title's words
    # as it reads them. Without the time and the prefix the words are fewer, never others.
    words = (text if text.isascii() else unicodedata.normalize("NFKC", text)).upper()
    if "&" in words or "+" in words:
        words = re.sub(r"\s\+\s", " AND ", words).replace("&", " AND ").replace("+", " PLUS ")
    found = _DESCRIBED.findall(words)
    found += [g.group(1) for g in map(backups.GLUED.fullmatch, found) if g]   # "SUNDANCETV" starts SUNDANCE
    if _starts(keys).isdisjoint(found):
        return False
    if _compact_region(_TIME_TAIL.sub("", text).strip()) not in keys:
        return False
    subtitle = guide.no_url(subtitle or "").strip()
    return not says(subtitle) or _only_time(subtitle) or is_filler_keys(subtitle, keys)


# Countries
# ----------------------------------------------------------------------

# ISO 3166-1: alpha-2, alpha-3, then the names a group or prefix may carry: English, and the common adjectives and
# native names. "The" is ignored, "&" is "and", and "Saint" is also read as "St". No "English" or "Spanish": as a
# mark they are languages.
COUNTRIES = """
AD AND Andorra
AE ARE United Arab Emirates/UAE
AF AFG Afghanistan/Afghan
AG ATG Antigua and Barbuda/Antigua
AI AIA Anguilla
AL ALB Albania/Albanian/Shqip/Shqiperi
AM ARM Armenia/Armenian
AO AGO Angola
AQ ATA Antarctica
AR ARG Argentina/Argentine/Argentinian
AS ASM American Samoa
AT AUT Austria/Austrian/Osterreich
AU AUS Australia/Australian
AW ABW Aruba
AX ALA Aland Islands/Aland
AZ AZE Azerbaijan/Azerbaijani/Azeri
BA BIH Bosnia and Herzegovina/Bosnia/Bosnian/Bosna
BB BRB Barbados
BD BGD Bangladesh/Bangladeshi/Bangla
BE BEL Belgium/Belgian/Belgie/Belgique
BF BFA Burkina Faso
BG BGR Bulgaria/Bulgarian
BH BHR Bahrain
BI BDI Burundi
BJ BEN Benin
BL BLM Saint Barthelemy/Saint Barts
BM BMU Bermuda
BN BRN Brunei Darussalam/Brunei
BO BOL Bolivia
BQ BES Bonaire, Sint Eustatius and Saba/Bonaire/Caribbean Netherlands
BR BRA Brazil/Brazilian/Brasil
BS BHS Bahamas
BT BTN Bhutan
BV BVT Bouvet Island
BW BWA Botswana
BY BLR Belarus
BZ BLZ Belize
CA CAN Canada/Canadian
CC CCK Cocos (Keeling) Islands/Cocos Islands/Keeling Islands
CD COD Congo (the Democratic Republic of the)/Democratic Republic of the Congo/DR Congo/DRC
CF CAF Central African Republic
CG COG Congo/Republic of the Congo
CH CHE Switzerland/Swiss/Schweiz/Suisse/Svizzera
CI CIV Cote d'Ivoire/Ivory Coast
CK COK Cook Islands
CL CHL Chile/Chilean
CM CMR Cameroon
CN CHN China/Chinese
CO COL Colombia/Colombian
CR CRI Costa Rica
CU CUB Cuba/Cuban
CV CPV Cabo Verde/Cape Verde
CW CUW Curacao
CX CXR Christmas Island
CY CYP Cyprus
CZ CZE Czechia/Czech Republic/Czech/Cesko/Ceska
DE DEU Germany/German/Deutschland/Deutsch
DJ DJI Djibouti
DK DNK Denmark/Danish/Danmark/Dansk
DM DMA Dominica
DO DOM Dominican Republic/Dominican
DZ DZA Algeria/Algerian/Algerie
EC ECU Ecuador
EE EST Estonia/Estonian/Eesti
EG EGY Egypt/Egyptian
EH ESH Western Sahara
ER ERI Eritrea
ES ESP Spain/Espana
ET ETH Ethiopia
FI FIN Finland/Finnish/Suomi
FJ FJI Fiji
FK FLK Falkland Islands/Falklands
FM FSM Micronesia/Federated States of Micronesia
FO FRO Faroe Islands/Faroes
FR FRA France/French/Francais
GA GAB Gabon
GB GBR United Kingdom/Great Britain/Britain/England/Scotland/Wales/Northern Ireland/British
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
GR GRC Greece/Greek/Hellas
GS SGS South Georgia and the South Sandwich Islands/South Georgia
GT GTM Guatemala
GU GUM Guam
GW GNB Guinea-Bissau
GY GUY Guyana
HK HKG Hong Kong
HM HMD Heard Island and McDonald Islands/Heard Island
HN HND Honduras
HR HRV Croatia/Croatian/Hrvatska
HT HTI Haiti/Haitian
HU HUN Hungary/Hungarian/Magyar/Magyarorszag
ID IDN Indonesia/Indonesian
IE IRL Ireland/Irish
IL ISR Israel/Israeli
IM IMN Isle of Man
IN IND India/Indian/Hindi
IO IOT British Indian Ocean Territory
IQ IRQ Iraq/Iraqi
IR IRN Iran/Iranian/Persian/Farsi
IS ISL Iceland/Icelandic
IT ITA Italy/Italian/Italia/Italiano
JE JEY Jersey
JM JAM Jamaica/Jamaican
JO JOR Jordan
JP JPN Japan/Japanese
KE KEN Kenya
KG KGZ Kyrgyzstan
KH KHM Cambodia
KI KIR Kiribati
KM COM Comoros
KN KNA Saint Kitts and Nevis/Saint Kitts
KP PRK Korea (the Democratic People's Republic of)/North Korea/Korea (North)
KR KOR Korea/South Korea/Republic of Korea/Korean
KW KWT Kuwait
KY CYM Cayman Islands
KZ KAZ Kazakhstan
LA LAO Lao People's Democratic Republic/Laos
LB LBN Lebanon/Lebanese
LC LCA Saint Lucia
LI LIE Liechtenstein
LK LKA Sri Lanka
LR LBR Liberia
LS LSO Lesotho
LT LTU Lithuania/Lithuanian/Lietuva
LU LUX Luxembourg
LV LVA Latvia/Latvian/Latvija
LY LBY Libya
MA MAR Morocco/Moroccan/Maroc
MC MCO Monaco
MD MDA Moldova/Republic of Moldova
ME MNE Montenegro
MF MAF Saint Martin
MG MDG Madagascar
MH MHL Marshall Islands
MK MKD North Macedonia/Macedonia/Macedonian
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
MX MEX Mexico/Mexican
MY MYS Malaysia/Malaysian/Malay
MZ MOZ Mozambique
NA NAM Namibia
NC NCL New Caledonia
NE NER Niger
NF NFK Norfolk Island
NG NGA Nigeria
NI NIC Nicaragua
NL NLD Netherlands/Holland/Dutch/Nederland/Nederlands
NO NOR Norway/Norwegian/Norge/Norsk
NP NPL Nepal
NR NRU Nauru
NU NIU Niue
NZ NZL New Zealand
OM OMN Oman
PA PAN Panama
PE PER Peru/Peruvian
PF PYF French Polynesia/Tahiti
PG PNG Papua New Guinea
PH PHL Philippines/Filipino/Pinoy
PK PAK Pakistan/Pakistani
PL POL Poland/Polish/Polska/Polski
PM SPM Saint Pierre and Miquelon
PN PCN Pitcairn
PR PRI Puerto Rico
PS PSE Palestine/State of Palestine
PT PRT Portugal/Portuguese
PW PLW Palau
PY PRY Paraguay
QA QAT Qatar
RE REU Reunion
RO ROU Romania/Romanian
RS SRB Serbia/Serbian/Srbija
RU RUS Russian Federation/Russia/Russian
RW RWA Rwanda
SA SAU Saudi Arabia/Saudi
SB SLB Solomon Islands
SC SYC Seychelles
SD SDN Sudan
SE SWE Sweden/Swedish/Sverige/Svenska
SG SGP Singapore
SH SHN Saint Helena
SI SVN Slovenia/Slovenian/Slovenija
SJ SJM Svalbard and Jan Mayen/Svalbard
SK SVK Slovakia/Slovak/Slovensko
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
TH THA Thailand/Thai
TJ TJK Tajikistan
TK TKL Tokelau
TL TLS Timor-Leste/East Timor
TM TKM Turkmenistan
TN TUN Tunisia/Tunisian/Tunisie
TO TON Tonga
TR TUR Turkiye/Turkey/Turkish/Turk
TT TTO Trinidad and Tobago/Trinidad
TV TUV Tuvalu
TW TWN Taiwan
TZ TZA Tanzania/United Republic of Tanzania
UA UKR Ukraine/Ukrainian
UG UGA Uganda
UM UMI United States Minor Outlying Islands/US Minor Outlying Islands
US USA United States/United States of America/America/American
UY URY Uruguay
UZ UZB Uzbekistan
VA VAT Holy See/Vatican City/Vatican
VC VCT Saint Vincent and the Grenadines/Saint Vincent
VE VEN Venezuela/Venezuelan
VG VGB Virgin Islands (British)/British Virgin Islands
VI VIR Virgin Islands (U.S.)/US Virgin Islands/Virgin Islands
VN VNM Viet Nam/Vietnam/Vietnamese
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
_REGIONAL_MARKS = (
    "EX-YU", "EXYU", "LATAM", "LATINO", "LATIN", "LAT", "ARAB", "ARABIC", "AFR", "AFRICA", "AFRICAN", "NORDIC",
    "SCANDINAVIA", "SCANDINAVIAN", "EU", "EUROPE", "EUROPEAN", "BALKAN", "BALKANS", "ASIA", "ASIAN", "CARIBBEAN",
    "BENELUX", "MENA", "MIDDLE EAST",
    "LATIN AMERICA", "SOUTH AMERICA", "CENTRAL AMERICA")
# The mark of a prefix with a word that is not known. Like REGIONAL it is never allowed.
UNKNOWN = "unknown"
_PLAN_WORDS = backups.QUALITY | {"HQ", "LQ", "ULTRA", "PREMIUM", "PLATINUM", "GOLD", "BASIC", "EXCLUSIVE"}
# Alternate feeds and "Live" channels have programs of their own. backups.describe drops ALT and LIVE, right for
# backups. Here they stay, with the number after them: "ESPN Alt 2" is not "ESPN2 Alt".
_OWN_WORDS = {"ALT", "ALTERNATE", "LIVE"}
_OWN_FEED = re.compile(r"(?<![A-Z0-9])(ALT|ALTERNATE|LIVE)(?:[\W_]*(\d{1,2}))?(?![A-Z0-9])")
# Besides countries, the words of a prefix that do not change which channel follows.
_HARMLESS = (_PLAN_WORDS - _OWN_WORDS) | backups.FILLER | {
    "CHANNELS", "NETWORKS", "TEAMS", "EVENTS", "PPV", "LOCAL", "LOCALS", "SPORTS", "NEWS", "MOVIES", "KIDS", "FAMILY",
    "MUSIC", "ENTERTAINMENT", "DOCUMENTARY", "NFL", "NBA", "WNBA", "MLB", "NHL", "MLS", "NCAA", "NCAAF", "NCAAB", "UFC",
    "PGA", "NASCAR"}
_BAR = "|\u2502\u2503"
# One prefix, after any symbols: "[US VIP] ", "UK VIP| ", or a single word as in "US: " and "US - ".
_PREFIX = re.compile(rf"[^\w\[]*(?:\[([^\]]*)\]|([^{_BAR}]*)[{_BAR}]"
                     r"|(EX-YU|[A-Z0-9.]{2,12})(?:\s*:|\s+[-\u2013\u2014]))\s*", re.I)
# Flag emoji: two regional letters, or a black flag spelling "gbeng", "gbsct" or "gbwls" in tag characters.
_FLAG = re.compile("([\U0001F1E6-\U0001F1FF]{2})|\U0001F3F4([\U000E0061-\U000E007A]{2})[\U000E0020-\U000E007F]*")


def _fold(text):
    """The text without accents, and with superscripts and other styled letters as plain ones."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c))


def _flag_mark(m):
    first = 0x1F1E6 if m.group(1) else 0xE0061
    return " %s| " % "".join(chr(ord(c) - first + ord("A")) for c in m.group(1) or m.group(2))


def _fold_name(text):
    """_fold, with a flag written as its country's prefix ("GB| ")."""
    return _FLAG.sub(_flag_mark, _fold(text))


def _other_script(text):
    """True when folded text has letters describe would drop, leaving only its digits."""
    return any(c.isalpha() and not c.isascii() for c in text)


def _words(text):
    """The words of folded text, for the country table and the word lists."""
    text = text.upper().replace(".", "").replace("&", " AND ")
    return tuple(w for w in re.findall(r"[A-Z0-9]+", text) if w != "THE")


def _country_table():
    table = {_words(mark): REGIONAL for mark in _REGIONAL_MARKS}
    table.update({(code,): alpha3 for code, alpha3 in _PROVIDER_CODES.items()})
    for line in COUNTRIES.strip().splitlines():
        alpha2, alpha3, names = line.split(None, 2)
        table[alpha2,] = table[alpha3,] = alpha3
        for name in names.split("/"):
            words = _words(name)
            table[words] = table[tuple("ST" if w == "SAINT" else w for w in words)] = alpha3
    for code in _NOT_MARKS:
        del table[code,]
    return table


_COUNTRY_OF = _country_table()
_LONGEST_NAME = max(map(len, _COUNTRY_OF))


def _country_at(words, i):
    """(country, number of words) of the longest country name or code at words[i], else (None, 0)."""
    for n in range(min(len(words) - i, _LONGEST_NAME), 0, -1):     # "Guinea-Bissau" before "Guinea"
        if words[i:i + n] in _COUNTRY_OF:
            return _COUNTRY_OF[words[i:i + n]], n
    return None, 0


_BRACKETS = re.compile(r"[(\[{]([^)\]}]*)[)\]}]?")
# A dash needs a space: "Drive-In" is one word.
_SEPARATOR = re.compile(rf"[{_BAR}:/]|\s[-\u2013\u2014]|[-\u2013\u2014]\s")
# Codes that at the end of a group are "&" ("Music & TV"), a time zone, National Geographic, SiriusXM and a conference.
_NOT_ENDS = {"AND", "EST", "ET", "GEO", "SXM", "MAC"}
# Codes that are ordinary words: in a group only as "IT", not "it".
_ORDINARY = {"AM", "AS", "AT", "BE", "DO", "IN", "IS", "IT", "ME", "MY", "NO", "SO", "TO"}


def _trimmed(text):
    """The words of a part of a group, without quality words and numbers around them."""
    words = _words(text)
    keep = [i for i, w in enumerate(words) if not (w.isdigit() or w in _PLAN_WORDS or w in backups.FILLER)]
    return words[keep[0]:keep[-1] + 1] if keep else ()


def _end_marks(text, start=False):
    """The country a part of a group ends with, and with start also the one it starts with. Two letters other than UK
    count only when there is nothing else."""
    words, marks = _trimmed(text), []
    lengths = range(min(len(words), _LONGEST_NAME), 0, -1)
    names = [next((words[:n] for n in lengths if words[:n] in _COUNTRY_OF), None)] if start else []
    last = next((words[-n:] for n in lengths if words[-n:] in _COUNTRY_OF), None)
    if last and words[:-len(last)][-1:] != ("NEW",):        # New Mexico, New Jersey, New England
        names.append(last)
    for name in filter(None, names):
        code = name[0] if len(name) == 1 else ""
        short = len(code) == 2 and code != "UK"
        if code not in _NOT_ENDS and not (short and (len(words) > 1 or (code in _ORDINARY and code not in text))):
            marks.append(_COUNTRY_OF[name])
    return marks


@functools.lru_cache(maxsize=4096)
def _group_marks(group):
    """The countries a group says. A group is free text: only its first words count, after quality and plan words, with
    the others in the same brackets ("[US/UK] Sports"). Without a country there its last words and what is in brackets."""
    text = _FLAG.sub(lambda m: " (%s) " % _flag_mark(m).strip(" |"), _fold(group))
    words = _words(text)
    start = next((i for i, w in enumerate(words) if w not in _PLAN_WORDS), len(words))
    first, n = _country_at(words, start)
    if first and not (n == 1 and words[start] in _ORDINARY and not re.search(r"\b%s\b" % words[start], text)):
        lead = next((m for m in _BRACKETS.finditer(text)
                     if len(_words(text[:m.start()])) <= start < len(_words(text[:m.end()]))), None)
        sides = re.split("[/,|&+]", lead.group(1)) if lead else []
        return tuple(dict.fromkeys([first] + [m for side in sides[1:] for m in _group_marks(side)]))
    found = [m for part in _BRACKETS.findall(text) for side in re.split("[/,|]", part) for m in _side_marks(side)]
    parts = [p for p in _SEPARATOR.split(_BRACKETS.sub(" ", text)) if _trimmed(p)]
    return tuple(dict.fromkeys(found + (_end_marks(parts[-1]) if parts else [])))


def _side_marks(side):
    """The countries of one side of a trailing bracket. "&" or "+" joins countries only when every piece is one: "US & UK",
    not "AT&T"."""
    pieces = [_end_marks(piece, True) for piece in re.split("[&+]", side)]
    return [m for marks in pieces for m in marks] if len(pieces) > 1 and all(pieces) else _end_marks(side, True)


def _prefix_marks(prefix):
    """The countries in a prefix, in order, ending with UNKNOWN at the first word that is not known."""
    if _other_script(prefix):
        return [UNKNOWN]
    words, marks, i = _words(prefix), [], 0
    while i < len(words):
        found, n = (None, 1) if words[i] in _HARMLESS or (i and words[i] == "AND") else _country_at(words, i)
        if not n:
            return marks + [UNKNOWN]
        marks += [found] if found else []
        i += n
    return marks


def _split_prefixes(text):
    """(marks, the rest, what follows the prefixes) of a folded name. Known prefixes are taken off. The first with an
    unknown word stays in the rest, so the name never equals the one without it."""
    marks = []
    while m := _PREFIX.match(text):
        found = _prefix_marks(next(g for g in m.groups() if g is not None))
        # A longer word before a colon or dash is the name itself, or stays in it ("Survivor: ", "Germany: ").
        if m.group(3) and len(m.group(3).replace(".", "")) > 4 and found != [REGIONAL]:
            break
        marks += found
        if UNKNOWN in found:
            return marks, text, text[m.end():]
        text = text[m.end():]
    return marks, text, text


def country(name, group):
    """The alpha-3 code of the country a stream's name, or else its group, is marked with; None without a mark.
    Quality and plan words before the mark are skipped, and a flag emoji counts as its country's code.
    A mark for several countries (EX-YU, LATAM, ARABIC) gives REGIONAL, which is no ISO code and never in the
    allowed set, so such a stream matches nothing by name or call sign."""
    return next((m for m in _read(name or "").marks if m != UNKNOWN), None) or next(
        iter(_group_marks(group or "")), None)


def marks(name, group):
    """Every country mark of a stream's name, with UNKNOWN for a prefix that is not known, and its group's when the name
    says no country. A stream matches a station by name or call sign only when all of them are allowed."""
    found = set(_read(name or "").marks)
    return found if found - {UNKNOWN} else found.union(_group_marks(group or ""))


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

_Name = collections.namedtuple("_Name", "marks call key compact feed own")       # own: _OWN_FEED's words


def _numbered(call, number):
    """A number of 2 or more is a subchannel, with programs of its own: "WJZ-DT2" is "WJZ-2"."""
    return f"{call}-{int(number)}" if int(number or 1) > 1 else call


def _subchannel(text, call):
    """The subchannel a name gives for its call sign: "WJZ-DT2", "(WJZ) HD 2", "13.2". Any other number after the
    call sign is read as one too: a miss, not a wrong schedule."""
    text = re.sub(r"[A-Z0-9]+", lambda m: "" if m.group() in backups.QUALITY else m.group(), text.upper())
    channel = r"\b\d{1,3}[.-](\d{1,2})\b"
    numbers = re.findall(channel, text)
    numbers += re.findall(rf"\b{call}(?:-?[A-Z]+)?[\W_]*(?:DT|D|CH|SUB)?[\W_]*(\d+)\b", re.sub(channel, " ", text))
    return max(map(int, numbers), default=1)


def _call(text):
    """A call sign as it is compared: "WJZ-TV", "WJZDT", "WJZDT1" and "WJZHD" are "WJZ", "WJZDT2" is "WJZ-2"."""
    call = re.sub(r"(?<=..)-?HD$", "", (text or "").strip().upper())
    m = _SUFFIX.fullmatch(call)
    return _numbered(m.group(1).rstrip("-"), m.group(2)) if m else call


def _is_broadcast(call):
    return bool(_BROADCAST.fullmatch(re.sub(r"-\d+$", "", call)))


def _call_in(text, code):
    """The broadcast call sign in a name, or "". code is the one describe found in parentheses. Any other code
    ("MLB", "SPANISH", "USA") is part of the name."""
    for found in (code, gracenote.explicit_callsign(text)):
        call = _call(found).split("-")[0]
        if _BROADCAST.fullmatch(call) and call not in _NOT_CALLS and (call,) not in _COUNTRY_OF:
            return _numbered(call, _subchannel(text, call))
    return ""


def _is_network(text, d):
    """True for a bare network, also with a country or quality word beside it ("CBS US", "FOX (USA)", "CBS HQ")."""
    if _NETWORK.fullmatch(d["compact"]):
        return True
    if not _NETWORK.search(d["compact"]):
        return False
    words, left, i = _words(text), [], 0
    while i < len(words):
        n = 0 if words[i] == "MY" else _country_at(words, i)[1]       # MyNetworkTV, not Malaysia
        if not n and words[i] not in _PLAN_WORDS | backups.FILLER | _OWN_WORDS:
            left.append(words[i])
        i += n or 1
    return bool(_NETWORK.fullmatch("".join(left)))


@functools.lru_cache(maxsize=65536)
def _read(name):
    """What a channel name says: the marks of its prefixes, its call sign, and its name by backups.describe, with an
    empty compact when that does not identify a channel (a bare network, no letters, another script)."""
    marks, rest, after = _split_prefixes(_fold_name(name[:500]))      # bounds the recursion below
    rest = re.sub("[|:]", " ", rest)       # or describe would drop an unknown prefix
    own = []

    def keep(m):
        own.append("%sFEED%s" % (m[1], int(m[2]) if m[2] else ""))       # one word that describe does not drop
        return own[-1]
    d = backups.describe(_OWN_FEED.sub(keep, rest.upper()))
    code = backups.describe(rest)["code"] if own else d["code"]
    compact = "" if _other_script(rest) or _is_network(rest, d) or d["compact"] == "".join(own) else d["compact"]
    if UNKNOWN in marks and not _read(after).compact:       # "XYZ| FOX" is as bare as "FOX"
        compact = ""
    # describe keeps one region word and drops the others: without them "Comedy Central East" is "Comedy TV".
    dropped = {backups.REGIONS[w] for w in d["words"] if w in backups.REGIONS} - {"EAST"}
    return _Name(tuple(marks), _call_in(rest, code), d["key"], compact, (d["region"], *sorted(dropped)), tuple(own))


def channel_key(name, group, allowed):
    """A key equal for two names of one channel. None for a country not allowed and for a name that does not
    say which channel it is, such as a bare network."""
    n = _read(name or "")
    if not marks(name, group) - {UNKNOWN} <= set(allowed):      # an unknown prefix is part of the key
        return None
    if n.call and UNKNOWN not in n.marks:
        return "call", n.call, *n.own
    return ("name", n.compact, n.feed) if n.compact else None


def countries(name, group, allowed):
    """The countries a stream is marked with, as same_airing compares them beside the channel key: a US and a UK channel can
    have one name. () without a mark, and when only one country is allowed."""
    return tuple(sorted(marks(name, group) - {UNKNOWN})) if len(allowed) > 1 else ()


def same_country(a, b):
    """Two countries() that can be of one channel."""
    return not a or not b or not set(a).isdisjoint(b)


class Stations:
    """The Gracenote stations of the Channels DVR channels, to look up the one a stream carries."""

    def __init__(self, channels):
        self._ids = set()
        self._calls = collections.defaultdict(list)         # call sign: [(station id, _Name)]
        self._names = collections.defaultdict(list)         # (key or compact, feed): [(station id, _Name)]
        self._calls_of = collections.defaultdict(set)       # station id: its call signs
        for ch in channels:
            station = str(ch.get("station") or "").strip()
            if not station:
                continue
            n = _read(ch.get("name") or "")
            self._ids.add(station)
            call = _call(ch.get("call_sign")) or n.call
            if call:
                self._calls[call].append((station, n))
                self._calls_of[station].add(call)
            if n.compact:
                self._names[n.key, n.feed].append((station, n))
                self._names[n.compact, n.feed].append((station, n))

    def find(self, name, group="", station_id="", call_sign="", allowed=frozenset({"USA"})):
        """(station id, "id" or "name") of the one station this stream can be, else None. "name" covers the call
        sign too: both are guesses the page labels."""
        station = str(station_id or "").strip()
        if station in self._ids:
            return station, "id"
        if not marks(name, group) <= set(allowed):
            return None
        n = _read(name or "")
        marked = country(name, group)
        countries = {marked} if marked else set(allowed)
        given = _call(call_sign)
        if given and n.call and given != n.call:
            return None
        call = given or n.call
        found = self._calls.get(call)
        if found and not _NETWORK.fullmatch(call):
            # A cable channel's West feed can be given its East call sign. In a broadcast station's name the word
            # is a place ("West Palm Beach").
            return self._only(found, countries, n.own, None if _is_broadcast(call) else n.feed)
        if n.call or not n.compact:
            return None
        named = self._only(self._names.get((n.key, n.feed), []) + self._names.get((n.compact, n.feed), []), countries,
                           n.own)
        calls = self._calls_of.get(named[0]) if named else None
        return None if given and calls and given not in calls else named

    @staticmethod
    def _only(found, countries, own, feed=None):
        """The one station found, if a channel name it was found by has no mark of another country and is no other
        feed."""
        if len({station for station, _ in found}) != 1:
            return None
        if any(countries.issuperset(n.marks) and n.own == own and feed in (None, n.feed) for _, n in found):
            return found[0][0], "name"
        return None


# Airings
# ----------------------------------------------------------------------

START_SLACK = 300     # seconds two sources may differ on one airing's start


@functools.lru_cache(maxsize=32768)
def _plain(text):
    """A title without case, accents and punctuation, in any script."""
    text = re.sub(r"['\u2018\u2019`]", "", _fold(text).casefold())
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


# Words that make another school of the name after them ("West Virginia", "Georgia Southern" for "Southern").
_SCHOOL_WORDS = {
    "north", "south", "east", "west", "northern", "southern", "eastern", "western", "northeast", "northeastern",
    "northwest", "northwestern", "southeast", "southeastern", "southwest", "southwestern", "central", "middle", "mid",
    "upper", "coastal", "old", "new", "state", "tech", "a", "m", "saint", "st", "mount", "fort", "george", "mary",
    "william", "christian", "wesleyan", "baptist", "methodist", "international", "women", "womens"}
# Before a team's name these are its city or region, not another school.
_CITIES = re.compile(r"\b(?:new (?:york|england|orleans|jersey)|(?:st|saint) louis|golden state)\b")
_CLUB_WORDS = {"the", "fc", "sc", "cf", "afc"}


def _same_team(a, b):
    """The same name, or one with more words before it ("Baltimore Ravens", "Ravens") that name no other school."""
    a, b = ([w for w in _plain(t).split() if w not in _CLUB_WORDS] for t in (a, b))
    short, long = sorted((a, b), key=len)
    if not short or long[-len(short):] != short:
        return False
    before = _CITIES.sub("city", " ".join(long[:-len(short)])).split()
    return not before or not (_SCHOOL_WORDS.intersection(before) or _SCHOOL_WORDS.issuperset(short))


# After a team's name these make another team of it ("Boston College", "Kansas City"), as the school words do.
_OTHER_AFTER = _SCHOOL_WORDS | {"college", "university", "city", "valley"}
_NOTE = re.compile(r"\s*(?:\([^()]*\)|\[[^\[\]]*\]|,.*|\s[-\u2013\u2014]\s.*|\sweek\s+\d+|\slive|\shd)\s*$", re.I)


def _same_team_longer(a, b):
    """_same_team, or one with more words after it ("Michigan", "Michigan Wolverines")."""
    if _same_team(a, b):
        return True
    a, b = ([w for w in _plain(t).split() if w not in _CLUB_WORDS] for t in (a, b))
    short, long = sorted((a, b), key=len)
    return bool(short) and long[:len(short)] == short and not (
        _OTHER_AFTER.intersection(long[len(short):]) or _SCHOOL_WORDS.issuperset(short))


# In a note these say whose game it is: "(Women)" and "(Men)" are two games of the same two teams.
_SQUADS = {"women": "women", "womens": "women", "ladies": "women", "men": "men", "mens": "men",
           "girls": "girls", "boys": "boys"}


def _without_notes(sides):
    """(two teams without what follows them, such as "(Live)" or ", Week 14", the numbers in that, the squads in that)"""
    last = sides[1]
    while True:
        shorter = _NOTE.sub("", last)
        if shorter == last or not _plain(shorter):
            notes = sides[1][len(last):]
            return (sides[0], last), re.findall(r"\d+", notes), {_SQUADS[w] for w in _plain(notes).split() if w in _SQUADS}
        last = shorter


@functools.lru_cache(maxsize=8192)
def _same_matchup(a, b):
    """Two subtitles name the same two teams, in either order. Stricter than events._same_game, which looks for one
    known game: here "Kansas at Iowa" and "Kansas State at Iowa State" can be on at the same time."""
    a, b = events._sides(a), events._sides(b)
    return bool(a and b) and any(_same_team(a[0], x) and _same_team(a[1], y) for x, y in (b, b[::-1]))


@functools.lru_cache(maxsize=8192)
def game_key(subtitle):
    """A key equal for any two subtitles that _same_matchup accepts, so only those with one key need comparing. None for
    a subtitle that names no game. Of each team it has the words from the last one that is no school word: the end that
    the longer and the shorter name share."""
    ends = set()
    for side in events._sides(subtitle or ""):
        words = [w for w in _plain(side).split() if w not in _CLUB_WORDS]
        if not words:
            return None
        ends.add(tuple(words[max((i for i, w in enumerate(words) if w not in _SCHOOL_WORDS), default=0):]))
    return frozenset(ends) or None


# "S05E03", "S5 E3", "Season 5, Episode 3", "Ep. 3"
_EPISODE = re.compile(r"\b(?:s(?:eason)?\s*(\d{1,4})\s*[,.:/-]?\s*e(?:p(?:isode)?)?|ep(?:isode)?)\.?\s*#?(\d{1,4})\b",
                      re.I)
_PART = re.compile(r"\b(?:part|pt)\b\.?\s*(\d+|[ivx]+|one|two|three|four|five|six)\b", re.I)
_PARTS = {word: str(n) for words in ("one two three four five six", "i ii iii iv v vi")
          for n, word in enumerate(words.split(), 1)}
# What can follow an episode's name. Fewer than after two teams: ", Part 1" and "(1)" are part of the name.
_WORD = r"(?:live|new|u?hd|fhd|4k|repeat|rerun|week\s+\d+)"
_EPISODE_NOTE = re.compile("(?:%s)\\s*$" % "|".join((
    r"\s*[(\[]\s*(?:%s(?:[\s,/]+%s)*)?\s*[)\]]" % (_WORD, _WORD),         # "(New, HD)", and the "()" around a mark
    r"(?:^|,|\s[-\u2013\u2014|])\s*" + _WORD,                             # ", New", " - Live", or nothing else
    r"\s(?:u?hd|fhd|4k|week\s+\d+)", r"\s*[-\u2013\u2014|,:]")), re.I)

_Said = collections.namedtuple("_Said", "season episode part name text")


@functools.lru_cache(maxsize=65536)
def _said(subtitle):
    """What a subtitle says: season, episode and part number, and the episode's name or the teams, as written and as
    _plain. No name is left of a subtitle that is only a mark or a note ("S05E03", "Live", "Week 14")."""
    name = _fold(subtitle or "")
    mark, part = _EPISODE.search(name), _PART.search(name)
    season, episode = (int(n) if n else None for n in mark.groups()) if mark else (None, None)
    part = part and _PARTS.get(part[1].lower(), part[1].lower().lstrip("0"))
    name, before = _EPISODE.sub(" ", name).strip(" -\u2013\u2014|:,."), None
    while name != before:
        before, name = name, _EPISODE_NOTE.sub("", name)
    return _Said(season, episode, part, name, _plain(name))


def names(subtitle):
    """The subtitle names an episode or a game."""
    return bool(_said(subtitle).text)


def says(subtitle):
    """The subtitle tells the program from others: by name, or by the number of the episode."""
    said = _said(subtitle)
    return bool(said.text) or said.episode is not None


def _other_number(a, b):
    """Two _said have different episode, season or part numbers."""
    return any(x is not None and y is not None and x != y for x, y in zip(a[:3], b[:3]))


@functools.lru_cache(maxsize=65536)
def different(a, b):
    """Two subtitles that cannot be one program, also on one station: they have different numbers, or name different
    episodes or games. One name can have a mark or a note more, and a team's name more words."""
    a, b = _said(a), _said(b)
    if _other_number(a, b):
        return True
    if not a.text or not b.text or a.text == b.text:
        return False
    if _same_matchup(a.name, b.name):
        return False
    x, y = events._sides(a.name), events._sides(b.name)
    if a.part != b.part or not x or not y:
        return True
    (x, numbers, squads), (y, others, their_squads) = _without_notes(x), _without_notes(y)
    return (bool(numbers and others and numbers != others) or bool(squads and their_squads and squads != their_squads)
            or not any(_same_team_longer(x[0], first) and _same_team_longer(x[1], second) for first, second in (y, y[::-1])))


def agree(a, b):
    """Two sets of subtitles, each of one program, can be of one program."""
    for number in ("season", "episode", "part"):
        mine, theirs = ({getattr(_said(s), number) for s in each} - {None} for each in (a, b))
        if mine and theirs and mine.isdisjoint(theirs):
            return False
    mine, theirs = ([s for s in each if names(s)] for each in (a, b))
    return not mine or not theirs or any(not different(x, y) for x in mine for y in theirs)


def other_episode(a, b):
    """Two episode numbers ("season.episode", index.episode_number) of different episodes: a part both know differs.
    Without a number, or with only the season, nothing is said. A season that is a year (daily shows in some guides)
    and one that is a count are two ways of numbering one season: only their episodes are compared."""
    if not (a and b):
        return False
    (x, x_episode), (y, y_episode) = ((n.split(".") + [""])[:2] for n in (a, b))
    if x and y and (len(x) >= 4) != (len(y) >= 4):
        x = y = ""
    return any(m and n and m != n for m, n in ((x, y), (x_episode, y_episode)))


def same_subtitle(a, b):
    """Two subtitles that say the same: the same words, or the same game."""
    return says(a) and says(b) and (_plain(a) == _plain(b) or _same_matchup(a, b))


def same_airing(a, b):
    """Two airings (start, title, subtitle, program_id, station, channel_key, countries, and episode when known) from
    different sources are one. Different episodes or games never are, also on one station: one of the two guides is
    another station's."""
    if abs(a.start - b.start) > START_SLACK:
        return False
    if a.program_id and a.program_id == b.program_id:
        return True
    title = _plain(a.title or "")
    if not title or title != _plain(b.title or "") or different(a.subtitle, b.subtitle):
        return False
    if other_episode(getattr(a, "episode", ""), getattr(b, "episode", "")):
        return False
    if same_subtitle(a.subtitle, b.subtitle):
        return True
    if a.program_id and b.program_id:
        return False        # two episodes or movies, whatever station
    if a.station and b.station:
        return a.station == b.station
    return (a.channel_key is not None and a.channel_key == b.channel_key
            and (a.channel_key[0] == "call" or same_country(a.countries, b.countries)))     # one call sign is one station
