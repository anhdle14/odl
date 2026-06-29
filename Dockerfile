# Builds the download engine: O'Reilly's safaribooks, pinned to a fork that
# uses the current /api/v2/epubs/ API. The upstream build calls the retired
# /api/v1/book/ endpoint and breaks on "Retrieving book info...".
#
# The image also bundles Calibre so it can convert the downloaded EPUB to PDF
# (`odl download --format pdf|both`). Calibre's PDF stage embeds QtWebEngine
# (Chromium), which refuses to run as root without --no-sandbox and needs an
# offscreen Qt platform; the ENVs below make headless conversion work.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install --no-install-recommends -y git calibre fonts-liberation \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

ENV QT_QPA_PLATFORM=offscreen \
    QTWEBENGINE_DISABLE_SANDBOX=1 \
    QTWEBENGINE_CHROMIUM_FLAGS="--no-sandbox --disable-gpu --disable-software-rasterizer"

RUN git clone --depth 1 --branch migrate-to-api-v2 \
    https://github.com/sohailnajar/safaribooks.git /safaribooks
WORKDIR /safaribooks
RUN pip3 install --no-cache-dir -r requirements.txt

# Teach safaribooks to hot-reload its cookie file mid-download (see the script).
COPY docker/patch_safaribooks.py /tmp/patch_safaribooks.py
RUN python3 /tmp/patch_safaribooks.py /safaribooks/safaribooks.py

COPY docker/sso /usr/bin/sso
COPY docker/login /usr/bin/login
COPY docker/odl-convert /usr/bin/odl-convert
RUN chmod +x /usr/bin/sso /usr/bin/login /usr/bin/odl-convert
