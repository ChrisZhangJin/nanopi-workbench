# Runner image for code runs whose tests need git. Fixtures select it with "image": "wb-runner-git:local".
# Build on this host (the runner itself never pulls or builds):
#   docker build -t wb-runner-git:local runner_image
# DEBIAN_MIRROR (default http://deb.debian.org) replaces only the apt server; packages are still verified against
# the Debian keys (Signed-By in debian.sources). Where the default is slow:
#   docker build -t wb-runner-git:local --build-arg DEBIAN_MIRROR=http://mirrors.aliyun.com runner_image
FROM python:3.11-slim
ARG DEBIAN_MIRROR=http://deb.debian.org
RUN sed -i "s|http://deb.debian.org|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
