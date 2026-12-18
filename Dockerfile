# One image for both programs. The default command runs the hub; the external proxy overrides it.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock
COPY hub ./hub
COPY config/hub.yaml ./config/hub.yaml
RUN useradd --no-create-home --uid 10001 hub
USER 10001
EXPOSE 8080
CMD ["uvicorn", "--factory", "hub.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
