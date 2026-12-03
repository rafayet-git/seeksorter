FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

USER 1000:1000
ENTRYPOINT ["seeksorter"]
