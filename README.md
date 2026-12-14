# online-sutaze

Projekt slúži na organizovanie online súťaží združenia STROM ako napríklad **Máš problém?!** a **Kôš**. Je možné ho použiť aj na sústredeniach alebo iných aktivitách, kde sa dá využiť tento herný systém.

## Inštalácia
Aplikácia beží na Pythone 3.13. Nainštaluj requirements:
```
pip install -r requirements.txt
```

## Inicializácia
```
python manage.py migrate
python manage.py loaddata base test_game test_team
```

## Spustenie
```
python manage.py runserver
```

## Deployment

Django uses `online_competitions.settings` for local runs and deployments.
Local runs write email to `emails/` and use a development signing key by
default. Set `DJANGO_SECRET_KEY` in the environment to retain an existing key.
Deployed environments require that variable and load their public settings
from the YAML file mounted by strom-infra.

Run **Deploy via strom-infra** on `master` to publish the Docker image to GHCR,
commit its source-SHA tag to the infrastructure repository, and dispatch deployment.
Set the `STROM_INFRA_DEPLOY_APP_CLIENT_ID` Actions variable and the
`STROM_INFRA_DEPLOY_APP_PRIVATE_KEY` Actions secret in this repository. Server
configuration, Django secrets, and first-cutover instructions are in
[strom-infra](https://github.com/ZdruzenieSTROM/strom-infra/blob/master/deploy/README.md).

Run **Deploy KOS test via strom-infra** to promote to the separate test environment.
