"""Video on demand in Emby: the same .strm folders and Movies and TV Shows libraries as Jellyfin (app/jellyfin.py).

Jellyfin was forked from Emby, and the calls coax makes (GET/POST/DELETE /Library/VirtualFolders, POST
/Library/VirtualFolders/Name, POST /Library/Refresh, GET /System/Info, GET /Environment/DirectoryContents) are in
both. So Emby is the Jellyfin class with its own config block ("emby": url, api_key, folder, emby_folder), its own
On demand choices (emby_all, emby_picks), its own state file (<data>/cache/emby-state.json) and these differences:

- Sign-in is an API key only (Emby's Dashboard, API Keys): no Quick Connect, no user sign-in, no Emby Connect.
- Library options: Emby's own names for what reads whole videos (chapter images, video preview thumbnails, intro
  and credits detection) are turned off as well as Jellyfin's.
- A library is made with query parameters, as Jellyfin's; if Emby refuses that form (4xx), it is sent again as a
  JSON body. Emby 4.10 removes a library by its ItemId and renames it by its Guid; by name is the fallback.
"""

from app import jellyfin as jellyfinmod
from app.jellyfin import JellyfinError


class Emby(jellyfinmod.Jellyfin):
    """Writes the .strm files, keeps the Movies and TV Shows libraries, asks Emby to scan."""

    DEST = "emby"
    LABEL = "Emby"
    FOLDER_ENV = "EMBY_FOLDER"
    NO_KEY = "Enter Emby's address and an API key in Settings (Emby Dashboard, API Keys)."
    REFUSED = "Emby refused the API key (%s); make a key in Emby's Dashboard, API Keys"

    @staticmethod
    def _token(settings):
        return (settings.get("api_key") or "").strip()   # an API key only

    @staticmethod
    def access_token(settings):
        # Emby's credential is its API key only: the inherited access_token would read
        # a Quick Connect-style token field token_of accepts, passing route preflight
        # for settings provisioning itself then rejects with NO_KEY.
        return Emby._token(settings)

    def _library_options(self, path):
        options = super()._library_options(path)
        # Emby's names for what reads the whole video (each read would hold a provider line for the movie's length):
        # chapter images (as Jellyfin), video preview thumbnails, and intro and credits detection.
        options.update({"ThumbnailImagesIntervalSeconds": -1, "SaveLocalThumbnailSets": False,
                        "EnableMarkerDetection": False, "EnableMarkerDetectionDuringLibraryScan": False})
        # A library made through Emby's API gets no metadata sources unless it names them (its setup screen turns on
        # the defaults): without them Emby matches nothing, so no posters, summaries or genres.
        options["TypeOptions"] = [
            {"Type": kind, "MetadataFetchers": fetchers, "MetadataFetcherOrder": fetchers,
             "ImageFetchers": images, "ImageFetcherOrder": images}
            for kind, fetchers, images in (
                ("Movie", ["TheMovieDb"], ["TheMovieDb", "FanArt"]),
                ("Series", ["TheMovieDb", "TheTVDB"], ["TheMovieDb", "TheTVDB", "FanArt"]),
                ("Season", ["TheMovieDb", "TheTVDB"], ["TheMovieDb", "TheTVDB", "FanArt"]),
                ("Episode", ["TheMovieDb", "TheTVDB"], ["TheMovieDb", "TheTVDB"]))]
        return options

    def _add_library(self, settings, name, kind, path):
        try:
            return super()._add_library(settings, name, kind, path)
        except JellyfinError as exc:
            if exc.status is None or not 400 <= exc.status < 500 or exc.status in (401, 403):
                raise
            self.log.info("Emby refused the query form of a new library (%s); sending it as a JSON body", exc.status)
        self._call(settings, "POST", "/Library/VirtualFolders", params={"refreshLibrary": "true"},
                   body={"Name": name, "CollectionType": "movies" if kind == "movies" else "tvshows", "Paths": [path],
                         "LibraryOptions": self._library_options(path)},
                   timeout=jellyfinmod.LIBRARY_TIMEOUT)

    def _library_ids(self, settings, name):
        return self._libraries(settings).get(name) or {}

    def _remove_library(self, settings, name):
        # Emby 4.10 removes a library by its ItemId (DELETE ?name= answers 500); older Emby takes the name.
        ids = self._library_ids(settings, name)
        if ids.get("id"):
            try:
                return self._call(settings, "DELETE", "/Library/VirtualFolders",
                                  params={"id": ids["id"], "refreshLibrary": "false"}, timeout=jellyfinmod.LIBRARY_TIMEOUT)
            except JellyfinError as exc:
                if exc.status is None or exc.status in (401, 403):
                    raise
        return super()._remove_library(settings, name)

    def _rename_library(self, settings, name, new_name):
        # Emby 4.10 renames a library by its Guid (by name it answers 500 "Unrecognized Guid format").
        ids = self._library_ids(settings, name)
        if ids.get("guid"):
            try:
                return self._call(settings, "POST", "/Library/VirtualFolders/Name",
                                  params={"id": ids["guid"], "newName": new_name, "refreshLibrary": "false"},
                                  timeout=jellyfinmod.LIBRARY_TIMEOUT)
            except JellyfinError as exc:
                if exc.status is None or exc.status in (401, 403):
                    raise
        return super()._rename_library(settings, name, new_name)

    # -- Live TV hooks: Emby's tuner/guide Type strings are closed-source, so discover them; its
    # -- ManageLiveTV capability refusal must not be misreported as a bad API key. No Premiere probes,
    # -- no timer/recording writes (maintainer call): provisioning proceeds, DVR stays backend-side.

    def _live_types(self, settings, path):
        """The server's offered Type strings at `path` ([{"Type": ..., "Name": ...}]); [] when undiscoverable."""
        try:
            answer = self._call(settings, "GET", path)
        except JellyfinError:
            return []
        if isinstance(answer, dict):
            answer = answer.get("Items") or []
        if not isinstance(answer, list):
            return []
        return [e for e in answer if isinstance(e, dict)]

    def _live_pick_type(self, settings, path, fallback, needle="m3u"):
        for entry in self._live_types(settings, path):
            stamp = "%s %s %s" % (entry.get("Type") or "", entry.get("Name") or "", entry.get("Id") or "")
            if needle in stamp.lower():
                return entry.get("Type") or entry.get("Id") or fallback
        return None   # undiscoverable: callers preserve a found object's Type on update, fallback only on create

    def _live_tuner_type(self, settings):
        return self._live_pick_type(settings, "/LiveTv/TunerHosts/Types", "m3u")   # probe E1 fallback

    def _live_guide_type(self, settings):
        return self._live_pick_type(settings, "/LiveTv/ListingProviders/Types", "xmltv", needle="xmltv")   # probe E3 fallback

    def _live_guide_params(self):
        return {"ValidateListings": "true"}   # the dashboard's xmltv.js form: validate before saving

    def _live_call(self, settings, method, path, params=None, body=None, timeout=jellyfinmod.TIMEOUT):
        try:
            return super()._call(settings, method, path, params=params, body=body, timeout=timeout)
        except JellyfinError as exc:
            if exc.status not in (401, 403) or path == "/System/Info":
                raise
            try:
                # J4: a bounded probe: this call exists only to classify the 401/403 above, so it
                # must not hold the live request for the full default timeout (30s).
                super()._call(settings, "GET", "/System/Info", timeout=10)   # reads work -> capability refusal, not a bad key
            except JellyfinError:
                raise exc
            raise JellyfinError(
                "Emby refused Live TV management for the API key (ManageLiveTV); read calls work, so this is not a "
                "bad key — enable Live TV management for the user behind the key, or sign in as an Emby administrator "
                "(probe E6)", 403)

    def _live_after_provision(self, settings, lineup_id, dest_url=None):
        # Record-only numbers audit: which tuner channels still have no guide mapping (never writes one).
        try:
            answer = self._live_call(settings, "GET", "/LiveTv/ChannelMappingOptions")
        except JellyfinError:
            return
        channels = (answer or {}).get("TunerChannels") or [] if isinstance(answer, dict) else []
        unmapped = [str(e.get("Name") or e.get("Id") or "") for e in channels
                    if isinstance(e, dict) and not e.get("ProviderChannelId")][:50]
        self._live_save(lineup_id, dest_url=dest_url,
                        mapping={"at": jellyfinmod._iso(jellyfinmod.time.time()), "unmapped": unmapped})

    def quick_connect(self, url):
        raise JellyfinError("Emby signs in with an API key only (Emby Dashboard, API Keys)")

    def quick_connect_poll(self, sid):
        return {"state": "error", "message": "Emby signs in with an API key only (Emby Dashboard, API Keys)"}

    def disconnect(self):
        return {"disconnected": False}
