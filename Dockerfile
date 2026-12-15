FROM python:3.15-trixie AS base

EXPOSE 8000

WORKDIR /app

COPY requirements.txt /app/

RUN ["pip", "install", "-r", "requirements.txt"]

COPY . /app/

FROM base AS managed
ENV DJANGO_SETTINGS_MODULE=online_competitions.settings
RUN command -v curl
CMD ["sh", "/app/docker-entrypoint.sh"]

# The default target is still used by the legacy production Compose file.
FROM base AS legacy
ARG SETTINGS_MODULE=online_competitions.settings.prod_settings
RUN chmod +x /app/entrypoint.sh
ENV DJANGO_SETTINGS_MODULE=$SETTINGS_MODULE

CMD ["/app/entrypoint.sh"]
