FROM python:3.13

ARG SETTINGS_MODULE=online_competitions.settings.prod_settings

EXPOSE 8000

WORKDIR /app

COPY requirements.txt /app/

RUN ["pip", "install", "-r", "requirements.txt"]

COPY . /app/

RUN chmod +x /app/entrypoint.sh
ENV DJANGO_SETTINGS_MODULE=$SETTINGS_MODULE
RUN command -v curl

CMD ["/app/entrypoint.sh"]
