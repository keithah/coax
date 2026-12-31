"""coax as a Plex server ("Coax"): on-demand titles served to the official Plex apps.

A real Plex Media Server runs beside coax as an identity sidecar: it is claimed to the owner's Plex account, holds
the machine identifier and the plex.direct certificate, and owns two small control libraries (section 1 movies,
section 2 TV). coax answers the Plex clients on its own port in that server's name, with the provider's titles in
place of the control libraries, and asks the sidecar whether each client token may see them.

The design and the Plex client contracts come from WonkVOD (https://github.com/WonkWorks/wonkvod, MIT); the code is
coax's own.

- library.py: the virtual catalog and every Plex-shaped answer (PlexLibrary).
- server.py: the HTTPS listener, routing, XML or JSON, and the service main starts and stops.
- auth.py: client tokens checked against the sidecar, cached.
- tls.py: the sidecar's identity and certificate.
- playback.py: media facts (ffprobe), play queues and the watched state.
- transcode.py: the universal transcoder for apps that cannot play a file as is (one ffmpeg per session).
"""
