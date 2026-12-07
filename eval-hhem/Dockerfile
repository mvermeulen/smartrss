FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

RUN pip install --no-cache-dir --upgrade pip hatchling uv

COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-hashes --no-emit-project -o requirements.txt \
    && pip install --no-cache-dir --prefix=/install --no-deps \
        --extra-index-url https://download.pytorch.org/whl/cpu \
        -r requirements.txt
# Re-install packages also present in builder's /usr/local (e.g. packaging via hatchling) into /install
RUN grep -E '^packaging==' requirements.txt > /tmp/overlap.txt \
    && pip install --no-cache-dir --prefix=/install --no-deps --ignore-installed -r /tmp/overlap.txt

COPY src ./src
RUN pip install --no-cache-dir --prefix=/install --no-deps --no-build-isolation .

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/usr/local/bin:$PATH" \
    HHEM_CACHE_DIR="/var/cache/hhem" \
    HF_HOME="/var/cache/hhem/hf" \
    HF_HUB_DISABLE_XET="1"

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash app \
    && mkdir -p /var/cache/hhem \
    && chown -R 1000:1000 /var/cache/hhem

COPY --from=builder /install /usr/local
WORKDIR /app

USER 1000:1000

EXPOSE 8180

CMD ["uvicorn", "eval_hhem.server:app", "--host", "0.0.0.0", "--port", "8180"]
