# Analyzer container: Python + our analyzer package, no git, no pip, no network at run time.
# Started with --network=none, a read-only root and the checkout mounted read-only at /work.
FROM python:3.11-slim

RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin sandbox \
 && mkdir /work && chown 1000:1000 /work

COPY packages/analyzer/src /opt/analyzer/src

ENV PYTHONPATH=/opt/analyzer/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 1000:1000
WORKDIR /work
ENTRYPOINT ["python", "-m", "devpilot_analyzer.scan"]
CMD ["/work/repo", "/work/meta.json"]
