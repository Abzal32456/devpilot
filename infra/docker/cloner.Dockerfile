# Clone container: git + shell, nothing else. No git-lfs (so LFS filters cannot run), no tini
# (the container is started with Init=true, i.e. Docker's own docker-init is PID 1).
FROM alpine:3.20

RUN apk add --no-cache git ca-certificates \
 && adduser -D -u 1000 -s /sbin/nologin sandbox \
 && mkdir /work && chown 1000:1000 /work

COPY --chmod=0755 infra/docker/clone.sh /usr/local/bin/clone.sh

# /work is where the per-scan volume is mounted; a fresh named volume copies this ownership.
USER 1000:1000
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/clone.sh"]
