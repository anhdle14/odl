# Builds the download engine: O'Reilly's safaribooks, pinned to a fork that
# uses the current /api/v2/epubs/ API. The upstream build calls the retired
# /api/v1/book/ endpoint and breaks on "Retrieving book info...".
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install --no-install-recommends -y git \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch migrate-to-api-v2 \
    https://github.com/sohailnajar/safaribooks.git /safaribooks
WORKDIR /safaribooks
RUN pip3 install --no-cache-dir -r requirements.txt

# Teach safaribooks to hot-reload its cookie file mid-download (see the script).
COPY docker/patch_safaribooks.py /tmp/patch_safaribooks.py
RUN python3 /tmp/patch_safaribooks.py /safaribooks/safaribooks.py

COPY docker/sso /usr/bin/sso
COPY docker/login /usr/bin/login
RUN chmod +x /usr/bin/sso /usr/bin/login
