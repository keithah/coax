"""A game's Gracenote airing, through coax's Gracenote guides (app.guide.airings): its description, picture and
program id for the game channel.

An airing is the game's when its title or subtitle names both teams (Gracenote puts the matchup in the subtitle:
"NFL Football" / "Buffalo Bills at Kansas City Chiefs") and it starts within CLOCK_NEAR of the game. Among several
airings (alternate casts, a Spanish feed) the pick is fixed, so the stored plan does not change from hour to hour.
"""

from app.guide import airings as gracenote

from . import common, match


def enabled(config):
    return bool(gracenote.guides(config))


def find(config, games):
    """{game key: {"desc", "image", "program_id", "guide"}} for the games with two teams that a Gracenote guide airs,
    fields only when not empty. Named events without teams must also match their competition."""
    asks, teams, shows = {}, {}, {}
    for g in games:
        names = [t.get("name") or "" for t in g.get("teams") or []]
        words = [max(set(match._words(t)) - match.SQUAD, key=len, default="") for t in names]
        if len(names) == 2 and all(words) and g.get("start"):
            asks[g["key"]], teams[g["key"]] = (" ".join(words), int(g["start"])), names
        elif not names and g.get("timed", True) and g.get("start"):
            title = common._key(g.get("title"))
            league = common._key((g.get("league") or {}).get("name"))
            if len(title.split()) >= 2 and league:
                asks[g["key"]] = (title, int(g["start"]))
                shows[g["key"]] = (title, league)
    found = gracenote.search(config, asks, int(common.CLOCK_NEAR.total_seconds()))
    out = {}
    for key, hits in found.items():
        start = asks[key][1]
        mine = []
        for rank, source, p in hits:
            if not (_is_game(p, teams[key]) if key in teams else _is_show(p, *shows[key])):
                continue
            desc = p.desc if common._key(p.desc) not in (common._key(p.title), common._key(p.subtitle)) else ""
            score = (rank, not desc, not p.image, abs(p.start - start), p.program_id, str(p.channel), p.start)
            mine.append((score, source, p, desc))
        if key in shows and len({p.start for _, _, p, _ in mine}) > 1:
            continue
        if mine:
            mine.sort(key=lambda row: row[0])
            _, source, p, _ = mine[0]
            desc = next((text for _, _, _, text in mine if text), "")
            image = next((other.image for _, _, other, _ in mine if other.image), "")
            out[key] = {f: v for f, v in (("desc", desc), ("image", image), ("program_id", p.program_id),
                                          ("guide", source)) if v}
    return out


def _is_game(p, teams):
    if match.NOT_LIVE.search("%s %s" % (p.title, p.subtitle)):
        return False
    return any((sides := match._sides(text)) and match._same(sides, teams) for text in (p.subtitle, p.title))


def _is_show(p, title, league):
    """The same named event and competition, including the session or fight card part."""
    if match.NOT_LIVE.search("%s %s" % (p.title, p.subtitle)):
        return False
    names = [common._key(s) for s in (p.title, p.subtitle) if s]
    if len(names) == 2:
        return sorted(names) == sorted([title, league])
    full = title if title.startswith(league + " ") else league + " " + title
    return bool(names and names[0] == full)
