FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --create-home panel && install -d -o panel -g panel -m 700 /data /keys
COPY app app

FROM base AS test
RUN pip install --no-cache-dir pytest==9.2.0 pytest-asyncio==1.5.0 httpx2==2.18.1
COPY tests tests
COPY pytest.ini .
USER panel
CMD ["python","-m","pytest","-q","-p","no:cacheprovider"]

FROM base AS runtime
USER panel
CMD ["python","-m","uvicorn","app.web:app","--host","0.0.0.0","--port","8765","--no-access-log","--no-proxy-headers"]
