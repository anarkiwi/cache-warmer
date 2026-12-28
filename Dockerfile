FROM python:3.15-slim AS runtime
WORKDIR /app
RUN apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends apt debian-archive-keyring \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

FROM runtime AS test-deps
RUN apt-get update --error-on=any \
    && apt-get install -y --no-install-recommends gpg gpg-agent \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt

FROM test-deps AS test
COPY cache_warmer/ cache_warmer/
COPY tests/ tests/
COPY pyproject.toml config.yaml.example ./
RUN black --check . && pylint cache_warmer tests && pysayme check --behaviour \
    && pytest -n auto --dist=worksteal --cov=cache_warmer --cov-fail-under=85 -v tests/

FROM runtime
COPY --from=test /app/cache_warmer/ cache_warmer/
CMD ["python", "-m", "cache_warmer.main"]
