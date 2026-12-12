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
    fields only when not empty."""
    asks, teams = {}, {}
    for g in games:
        names = [t.get("name") or "" for t in g.get("teams") or []]
        words = [max(set(match._words(t)) - match.SQUAD, key=len, default="") for t in names]
        if len(names) == 2 and all(words) and g.get("start"):
            asks[g["key"]], teams[g["key"]] = (" ".join(words), int(g["start"])), names
    found = gracenote.search(config, asks, int(common.CLOCK_NEAR.total_seconds()))
    out = {}
    for key, hits in found.items():
        start = asks[key][1]
        mine = [((rank, not p.desc, not p.image, abs(p.start - start), p.program_id, str(p.channel), p.start), source, p)
                for rank, source, p in hits if _is_game(p, teams[key])]
        if mine:
            _, source, p = min(mine)
            out[key] = {f: v for f, v in (("desc", p.desc), ("image", p.image), ("program_id", p.program_id),
                                          ("guide", source)) if v}
    return out


def _is_game(p, teams):
    if match.NOT_LIVE.search("%s %s" % (p.title, p.subtitle)):
        return False
    return any((sides := match._sides(text)) and match._same(sides, teams) for text in (p.subtitle, p.title))
