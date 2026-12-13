"""The Sports page's filter (config sports.filter): per dimension, show all, only show the items, or never show
them. A thing is listed only when every dimension lets it through. Page only: the guide never reads it."""

from . import regions

DIMS = ("sports", "regions", "countries", "leagues", "teams")


class Filter:
    def __init__(self, config):
        from . import index
        self.dims = {}
        for dim in DIMS:
            d = ((config.get("sports") or {}).get("filter") or {}).get(dim) or {}
            items = set(d.get("items") or ())
            if dim in ("leagues", "teams") and items:     # a key that became another's, like pins and follows
                items |= set(index.canonical(dim[:-1], items).values())
            self.dims[dim] = (d.get("mode") or "all", items)

    def ok(self, dim, value):
        """Whether one dimension lets this value through ("only" or "never" with nothing picked filters nothing)."""
        mode, items = self.dims[dim]
        return mode == "all" or not items or (value in items) == (mode == "only")

    def place(self, sport, country):
        return self.ok("sports", sport) and self.ok("regions", regions.region(country)) and self.ok("countries", country)

    def league(self, sport, country, key):
        return self.place(sport, country) and self.ok("leagues", key)

    def team(self, sport, country, key):
        return self.place(sport, country) and self.ok("teams", key)

    def active(self):
        """How many dimensions filter something."""
        return sum(1 for mode, items in self.dims.values() if mode != "all" and items)

    def only_teams(self):
        mode, items = self.dims["teams"]
        return mode == "only" and bool(items)

    def game(self, sport, country, league_key, team_keys):
        """A game: its league's place and league, and its teams ("only": one of them picked; "never": none)."""
        if not self.league(sport, country, league_key):
            return False
        mode, items = self.dims["teams"]
        if mode == "all" or not items:
            return True
        hit = bool(set(team_keys) & items)
        return hit if mode == "only" else not hit
