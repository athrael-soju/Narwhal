# Two images from one base image digest. The build stage creates a wheel. Each image installs the
# wheel with its dependencies at the versions that constraints-dev.txt pins.
#
# The narwhal image is the last stage, so it is the default target. It runs the router, the fleet
# controller and the endpoint picker, with the gateway extra, as the narwhal user:
#
#   docker build -t narwhal .
#   docker run --rm -p 8000:8000 -v "$PWD/config:/config:ro" \
#     -v "$PWD/runs:/home/narwhal/runs" -e NARWHAL_ROUTER_TOKEN narwhal \
#     narwhal-serve --fleet /config/fleet.json --host 0.0.0.0 --port 8000
#
# Profiles must be reachable at the config's profiles.path. The narwhal user, UID and GID 10001,
# needs write access to the journal and state paths in the runs mount. The Helm chart's pods run as
# the same IDs.
#
# The narwhal-host image runs the steps on an SSH host, and the fabric Jobs on Kubernetes. It adds
# the Docker CLI and Compose plugin, perftest and iperf3 built from their release tarballs,
# iproute2, util-linux, procps and the RDMA userspace with its mlx5 provider. It shares the narwhal
# image's Python, so code digests match those that the narwhal image computes.
#
#   docker build --target host -t narwhal-host .
#   docker run --rm --network host --user "$(id -u):$(id -g)" \
#     --group-add "$(stat -c %g /var/run/docker.sock)" \
#     -v /var/run/docker.sock:/var/run/docker.sock -v /dev:/dev:ro --gpus all \
#     -v "$root:$root" narwhal-host narwhal-engine inspect-host ...
#
# Its entry point refuses a remapped user namespace and a writable /dev, so every run mounts the
# host's /dev read-only. Inspection reads each node's POSIX ACL there, which a device node that
# --device creates lacks. --device still grants a device that a step opens.

FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build
WORKDIR /src
COPY . .
RUN pip install --no-cache-dir -c constraints-dev.txt build setuptools \
 && python -m build --wheel --no-isolation

# Tarballs checked by SHA-256 give perftest and iperf3 at their current releases. The trixie
# packages are older (perftest 25.01.0, iperf3 3.18).
FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS tools
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential autoconf automake libtool \
      pkg-config libibverbs-dev librdmacm-dev libibumad-dev libpci-dev \
 && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:de018b5252e2a7068c89fac8b35a295d83334f2b7814aa9532a2a8107b04a4a9 \
    https://github.com/esnet/iperf/releases/download/3.22.1/iperf-3.22.1.tar.gz /build/
ADD --checksum=sha256:36cc9b0235612017d2baa5f74ed114c963b602ba8c4424d79f98ffc18948b222 \
    https://github.com/linux-rdma/perftest/releases/download/26.07.8/perftest-26.07.8-0.157.ga31f9ea.tar.gz /build/
WORKDIR /build
RUN tar xzf iperf-3.22.1.tar.gz && cd iperf-3.22.1 \
 && ./configure --prefix=/opt/tools --disable-shared --without-openssl \
 && make -j"$(nproc)" && make install
RUN tar xzf perftest-26.07.8-0.157.ga31f9ea.tar.gz && cd perftest-26.07.8 \
 && ./configure --prefix=/opt/tools && make -j"$(nproc)" && make install

FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS host
# The Docker CLI and Compose plugin from Docker's trixie repository, whose signing key is
# checked by SHA-256 (fingerprint 9DC8 5822 9FC7 DD38 854A E2D8 8D81 803C 0EBF CD88).
ARG DOCKER_CLI=5:29.10.1-1~debian.13~trixie
ARG COMPOSE=5.8.1-1~debian.13~trixie
ADD --checksum=sha256:1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570 \
    https://download.docker.com/linux/debian/gpg /etc/apt/keyrings/docker.asc
RUN chmod 0644 /etc/apt/keyrings/docker.asc \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates iproute2 util-linux procps \
      libibverbs1 ibverbs-providers librdmacm1t64 libibumad3 libpci3 \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian trixie stable" \
      > /etc/apt/sources.list.d/docker.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends "docker-ce-cli=${DOCKER_CLI}" \
      "docker-compose-plugin=${COMPOSE}" \
 && rm -rf /var/lib/apt/lists/*
COPY --from=tools /opt/tools/bin/ /usr/local/bin/
RUN groupadd --system --gid 10001 narwhal \
 && useradd --system --uid 10001 --gid 10001 --create-home narwhal
COPY --from=build /src/dist/*.whl /src/constraints-dev.txt /tmp/
RUN wheel="$(ls /tmp/*.whl)" \
 && pip install --no-cache-dir -c /tmp/constraints-dev.txt "${wheel}" \
 && rm /tmp/*.whl /tmp/constraints-dev.txt
USER 10001:10001
WORKDIR /home/narwhal
ENTRYPOINT ["python3", "-I", "-m", "narwhal.deployment.host_image"]
CMD ["narwhal-engine", "--help"]

FROM python:3.15-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS narwhal
RUN groupadd --system --gid 10001 narwhal \
 && useradd --system --uid 10001 --gid 10001 --create-home narwhal
COPY --from=build /src/dist/*.whl /src/constraints-dev.txt /tmp/
RUN wheel="$(ls /tmp/*.whl)" \
 && pip install --no-cache-dir -c /tmp/constraints-dev.txt "${wheel}[gateway]" \
 && rm /tmp/*.whl /tmp/constraints-dev.txt
USER 10001:10001
WORKDIR /home/narwhal
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=4)"
ENTRYPOINT []
CMD ["narwhal-serve", "--help"]
