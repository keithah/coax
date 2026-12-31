"""A stand-in for app.plexserver.library.PlexLibrary (Builder A's), for the facade's tests: one movie and one show
with one season of one episode, shaped like PMS JSON, following the spec's interface."""

SECTIONS = {1: ("Coax Movies", "movie"), 2: ("Coax TV Shows", "show")}
PARTS = {201: {"provider_id": "p1", "kind": "m", "item_id": "42", "ext": "mkv", "title": "Raccoon Heist",
               "url": "http://coax.test/vod/p1/m/42.mkv"},
         401: {"provider_id": "p1", "kind": "e", "item_id": "77", "ext": "mp4", "title": "Cat Courtroom S01E01",
               "url": "http://coax.test/vod/p1/e/77.mp4"}}


class FakePlexLibrary:
    def __init__(self, get_config=None, base_url_fn=None, facts=None, view_state=None):
        self.get_config = get_config
        self.facts = facts or (lambda part: None)
        self.view_state = view_state
        self.images = {}          # (key, which) -> URL
        self.refreshed = 0
        self.calls = []

    # -- helpers
    def _media(self, part_id):
        info = PARTS[part_id]
        part = {"id": part_id, "key": "/library/parts/%d/file.%s" % (part_id, info["ext"]), "container": info["ext"]}
        media = {"id": part_id + 1000, "container": info["ext"], "Part": [part]}
        facts = self.facts(part_id)
        if facts:
            media.update({k: facts[k] for k in ("videoCodec", "audioCodec", "width", "height", "duration",
                                                 "bitrate") if k in facts})
            part["Stream"] = facts.get("streams") or []
        return [media]

    def _state(self, item):
        if self.view_state is not None:
            item.update(self.view_state.get(item["ratingKey"]))
        return item

    def _movie(self):
        return self._state({"ratingKey": "101", "key": "/library/metadata/101", "type": "movie",
                            "title": "Raccoon Heist", "librarySectionID": 1, "thumb": "/library/metadata/101/thumb/1",
                            "Media": self._media(201)})

    def _show(self):
        return {"ratingKey": "301", "key": "/library/metadata/301/children", "type": "show", "title": "Cat Courtroom",
                "librarySectionID": 2}

    def _season(self):
        return {"ratingKey": "302", "key": "/library/metadata/302/children", "type": "season", "title": "Season 1",
                "parentRatingKey": "301", "librarySectionID": 2}

    def _episode(self):
        return self._state({"ratingKey": "303", "key": "/library/metadata/303", "type": "episode", "title": "Pilot",
                            "parentRatingKey": "302", "grandparentRatingKey": "301", "librarySectionID": 2,
                            "Media": self._media(401)})

    @staticmethod
    def _box(items, **extra):
        box = {"size": len(items), "Metadata": items}
        box.update(extra)
        return {"MediaContainer": box}

    # -- the interface
    def sections(self):
        dirs = [{"key": str(sid), "title": title, "type": kind} for sid, (title, kind) in SECTIONS.items()]
        return {"MediaContainer": {"size": 2, "title1": "Plex Library", "Directory": dirs}}

    def section(self, sid):
        title, kind = SECTIONS[int(sid)]
        return {"MediaContainer": {"size": 0, "librarySectionID": int(sid), "title1": title, "viewGroup": kind}}

    def section_all(self, sid, start, size, sort=None, type_=None, filters=None):
        self.calls.append(("all", sid, start, size, sort, type_, filters))
        items = [self._movie()] if int(sid) == 1 else [self._show()]
        return self._box(items[start:None if size is None else start + size], totalSize=len(items))

    def metadata(self, rating_key, children=False):
        rating_key = str(rating_key)
        if children:
            kids = {"301": [self._season()], "302": [self._episode()]}.get(rating_key)
            return None if kids is None else self._box(kids, key=rating_key)
        item = {"101": self._movie, "301": self._show, "302": self._season, "303": self._episode}.get(rating_key)
        return None if item is None else self._box([item()])

    def grandchildren(self, rating_key, start, size):
        return self._box([self._episode()]) if str(rating_key) in ("301", "302") else None

    def search(self, query, limit=20):
        hubs = [{"type": "movie", "hubIdentifier": "movie", "size": 1, "Metadata": [self._movie()]},
                {"type": "show", "hubIdentifier": "show", "size": 1, "Metadata": [self._show()]}]
        return {"MediaContainer": {"size": 2, "Hub": hubs}}

    def hubs(self, section_id=None):
        hubs = [{"type": "movie", "hubIdentifier": "movie.recentlyadded", "size": 1, "Metadata": [self._movie()]},
                {"type": "show", "hubIdentifier": "tv.recentlyadded", "size": 1, "Metadata": [self._show()]}]
        if section_id is not None:
            hubs = [h for h in hubs if (h["type"] == "movie") == (int(section_id) == 1)]
        return {"MediaContainer": {"size": len(hubs), "Hub": hubs}}

    def part(self, part_id):
        return PARTS.get(int(part_id))

    def image_url(self, key, which):
        return self.images.get((str(key), which))

    def refresh(self):
        self.refreshed += 1
