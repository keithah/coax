# Third-party notices

coax adapts code or design from the projects below, and its image bundles the software listed after them. Their
licenses are reproduced or named here as they require.

## WonkVOD

<https://github.com/WonkWorks/wonkvod>

Used for: coax's Plex server (`app/plexserver/`): a virtual Plex server that takes its identity, certificate and
access checks from a claimed Plex Media Server beside it, with two control libraries granting Movies and TV Shows.
coax's code is its own Python, not a translation of WonkVOD's Go files.

```
MIT License

Copyright (c) 2026 Evan Cash / WonkWorks

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## ah4c (Android HDMI for Channels)

<https://github.com/sullrich/ah4c>

Used for: the hub's connection handling (`app/hub.py`) and the one-click "Add to Channels DVR" and source refresh
(`app/channels_dvr.py`), ported from its Go code (`main.go`, `m3uintegration.go`).

```
Unless noted at the top of each file, Copyright 2023 Fancy Bits, LLC

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

## pyzap2xml, jef/zap2xml and zap2it-GuideScraping

<https://git.sr.ht/~nwgh/pyzap2xml> (commit `4e50ce3`, CC0 1.0), <https://github.com/jef/zap2xml> (MIT),
<https://github.com/daniel-widrick/zap2it-GuideScraping> (MIT)

Used for: the free Gracenote listings source (`app/guide/zap2it.py`): the grid request and XMLTV mapping (pyzap2xml,
translated from jef/zap2xml), the lineup finder and categories (zap2it-GuideScraping).

```
MIT License

Copyright (c) 2021 Jeffrey LeCompte
Copyright (c) 2021 Daniel Widrick

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## qrcode-generator

<https://github.com/kazuhikoarase/qrcode-generator>, version 2.0.4

Used for: the QR code on the Link a TV page. `app/web/vendor/qrcode.mjs` is its `dist/qrcode.mjs`, unchanged (SHA-256
`ea91d7118a5395289170da848b7c6758b996163bfbccf312591ab65a4911b7c0`). The word "QR Code" is a registered trademark of
DENSO WAVE INCORPORATED.

```
MIT License

Copyright (c) 2009 Kazuhiko Arase

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Bundled in the image

- **Jellyfin's ffmpeg** (<https://github.com/jellyfin/jellyfin-ffmpeg>), GPL-3.0: installed unmodified from
  Jellyfin's package as the image's `ffmpeg` and `ffprobe`. Its source is available from that repository.
- **Python packages** from `requirements.txt`: requests (Apache-2.0), urllib3 (MIT), certifi (MPL-2.0),
  charset-normalizer (MIT), idna (BSD-3-Clause), cryptography (Apache-2.0 or BSD-3-Clause), cffi (MIT) and
  pycparser (BSD-3-Clause). Each package's license ships with it in the image.
- **Fonts**: Inter and JetBrains Mono, SIL Open Font License 1.1; the license texts are in `app/web/vendor/fonts/`.
- **Debian packages** of the base image and the GPU drivers: their copyright files are in `/usr/share/doc` in the
  image.

The `coax-plex` identity container runs the official Plex Media Server image (`plexinc/pms-docker`) unmodified, as
a separate container under Plex's own terms; it is not part of the coax image.
