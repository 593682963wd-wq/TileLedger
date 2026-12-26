FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --require-hashes -r requirements.txt \
    && useradd -u 10001 -M -s /usr/sbin/nologin ledger \
    && install -d -m 700 -o ledger -g ledger /app/.runtime /app/staticfiles
COPY manage.py .
COPY apps apps
COPY config config
COPY templates templates
COPY static static
COPY docker docker
RUN chmod -R a+rX manage.py apps config templates static docker
USER 10001:10001
EXPOSE 8000
CMD ["python", "docker/start.py"]
