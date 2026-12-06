# Treatwell watcher

Controleert De Artiesten Amsterdam op nieuwe beschikbaarheid voor **Vrouwen - Wassen, knippen & drogen** (€54; menu-item `TR3718139`, optie `6620587`). De ingestelde drempeldatum is exclusief: bij `2026-12-21` meldt de watcher alleen afspraken vóór 21 december.

De checker doet een gewone, cookie-loze HTTP GET naar de Treatwell-availabilitypagina en leest de ingebedde `global-state`-JSON uit de HTML. Er wordt maximaal één availability-check per 15 minuten gedaan. Als Treatwell de pagina- of responsevorm wijzigt, verstuurt de watcher een eenmalige foutmelding en logt de details.

## Installeren en testen op macOS

Open een terminal in deze map:

```sh
cd /path/to/treat_me_well
python3 -m venv .venv  # alleen nodig als .venv nog niet bestaat
.venv/bin/python -m pip install -r requirements.txt
```

De lokale `config.toml` bevat een willekeurige ntfy-topicnaam en staat daarom in `.gitignore`. Bewaar die naam privé. Pas instellingen aan in `config.toml`; `config.example.toml` is een veilig voorbeeld zonder topic. Lege `preferred_weekdays` en `preferred_times` betekenen dat alle dagen en tijden zijn toegestaan. Weekdagen gebruiken `0=maandag` tot `6=zondag`; tijden zijn exacte begintijden zoals `09:00`.

Installeer de gratis ntfy-app op je telefoon en abonneer je op de topicnaam uit `config.toml` (`treatwell-` gevolgd door de UUID). De topicnaam werkt als een gedeeld geheim: iedereen die hem kent kan de meldingen lezen. Deel hem niet en commit `config.toml` niet. De checker stuurt daarnaast een macOS-notificatie; macOS kan daarvoor toestemming vragen.

Voer eerst een handmatige check uit en test daarna beide meldkanalen:

```sh
.venv/bin/python watcher.py --once
.venv/bin/python watcher.py --test-notify
```

`--once` print alle gevonden tijden per datum vóór de drempeldatum. Een datum/tijd-combinatie wordt niet opnieuw gemeld zolang die onafgebroken beschikbaar blijft. Als de beschikbaarheid bij een latere succesvolle check verdwijnt en daarna terugkomt, volgt opnieuw een melding. `--test-notify` verstuurt een echte test-push naar ntfy.

## Lokale launchd-job

De lokale macOS-launchd-job is machine-specifiek en blijft buiten deze publieke repository. Als je die eerder hebt ingeschakeld, moet je hem stoppen zodra je de GitHub-workflow gaat gebruiken; zie het launchd-plist en de commando's in je lokale installatie. Anders kunnen beide installaties meldingen sturen.

## Datum aanpassen of opnieuw laten melden

Na het boeken: wijzig `cutoff_date` in `config.toml` naar de nieuwe gewenste exclusieve drempel, bijvoorbeeld `2027-01-15`. De eerste datum waarop je een melding wilt ontvangen moet dus vóór die waarde liggen. De bestaande state blijft behouden; wis `state.json` alleen als je alle op dat moment beschikbare plekken opnieuw wilt laten melden.

## GitHub Actions

De meegeleverde workflow `.github/workflows/watcher.yml` gebruikt dezelfde requests-variant, draait op een schema van elke 15 minuten en bewaart de state in GitHub Actions Cache. GitHub kan geplande jobs vertragen; dit is geen exacte klok. De macOS-notificatie is daar niet beschikbaar, maar ntfy wel.

De workflow is geschikt voor een publieke repository. Hij gebruikt gewone `requests`-HTTP-calls; Playwright en Chromium zijn niet nodig. Op GitHub is de macOS-notificatie expliciet uitgeschakeld en wordt alleen ntfy gebruikt. Alle ondersteunde instellingen kunnen lokaal uit `config.toml` komen of via environment variables worden overschreven (`VENUE_ID`, `MENU_ITEM_ID`, `OPTION_ID`, `TREATMENT_NAME`, `CUTOFF_DATE`, `TIMEZONE`, `PREFERRED_WEEKDAYS`, `PREFERRED_TIMES` en `NTFY_TOPIC`). In GitHub hoort alleen `NTFY_TOPIC` als repository secret te staan; zet nooit de waarde in een workflowbestand of log.

Voor gebruik in GitHub:

1. Commit de code, `config.example.toml` en workflow, maar **niet** `config.toml`, `state.json` of logs.
2. Voeg in repository **Settings → Secrets and variables → Actions** een secret `NTFY_TOPIC` toe. De workflow geeft de waarde alleen als environment variable door; de watcher logt de topic niet.
3. Schakel Actions in. De workflow heeft ook `workflow_dispatch` voor handmatig starten.

GitHub Actions is een alternatief voor launchd; gebruik niet beide tegelijk tenzij dubbele checks (en extra verkeer) gewenst zijn.

### Workflow pauzeren of uitzetten

Na het boeken kun je de workflow pauzeren via **Actions → Treatwell availability watcher → ⋯ → Disable workflow**. Je kunt hem ook weer inschakelen via dezelfde plek. Met GitHub CLI:

```sh
gh workflow disable watcher.yml
gh workflow enable watcher.yml
```

Het schema kan door GitHub vertraagd worden; de cron is elke 15 minuten maar geen exacte planning.