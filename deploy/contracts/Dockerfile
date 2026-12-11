FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt requirements-contracts.txt ./
RUN python -m pip install -r requirements-contracts.txt \
    && groupadd --system app \
    && useradd --system --gid app --home-dir /app app \
    && install -d -o app -g app /app/data/contracts

COPY backend backend

USER app
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "backend.app.contracts.main:app", "--host", "0.0.0.0", "--port", "8000"]
