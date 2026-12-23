FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DEBIAN_FRONTEND=noninteractive \
    TZ=America/New_York

WORKDIR /app

COPY requirements.txt .
RUN apt-get update \
 && apt-get install -y --no-install-recommends xvfb xauth tzdata fonts-liberation fonts-noto-cjk ca-certificates \
 && pip install --no-cache-dir -r requirements.txt \
 && python -m patchright install --with-deps chromium \
 && python -m patchright install-deps firefox \
 && rm -rf /var/lib/apt/lists/*

RUN useradd -m solver && chown -R solver:solver /app /ms-playwright /usr/local/lib/python3.12/site-packages/fpgen
COPY --chown=solver:solver api_solver.py entrypoint.sh ./
RUN chmod +x entrypoint.sh

USER solver
RUN python -m camoufox fetch
EXPOSE 5000
ENTRYPOINT ["./entrypoint.sh"]
