# Strompreis-Prognose (Home-Assistant-App)

48-Stunden-Prognose des österreichischen Day-Ahead-Strompreises (EPEX AT). Die App
läuft als lokale App neben Home Assistant auf dem Raspberry Pi und meldet ihre
Ergebnisse per MQTT.

## Was sie macht

| Schritt | Wann |
|---|---|
| Börsenpreise holen (aWATTar AT) | jede Stunde um :07 |
| Wetterprognose für 13 Punkte in DE/AT und deinen Standort (Open-Meteo) | jede Stunde |
| Flussabfluss von Donau, Inn, Enns und Drau (GloFAS über Open-Meteo) | jede Stunde |
| Last- und Wind/PV-Prognosen DE+AT (energy-charts.info ohne Anmeldung, oder ENTSO-E mit Token) | jede Stunde |
| Modell neu trainieren und ehrlichen Rückblick über 28 Tage rechnen | täglich gegen 3 Uhr |
| Prognose speichern und mit den echten Preisen vergleichen | jede Stunde |

Beim ersten Start lädt die App rund 1,5 Jahre Historie. Das dauert einige Minuten.
Last- und Wind/PV-Prognosen gehen nur so weit ein, wie sie zum Prognosezeitpunkt
tatsächlich veröffentlicht waren (Folgetag ab 19 Uhr), im Training wie im Betrieb.

## Sensoren in Home Assistant

Sie erscheinen automatisch unter dem Gerät **„Strompreis-Prognose“**:

| Sensor | Inhalt |
|---|---|
| `sensor.strompreis_prognose_prognose` | Preis jetzt, Attribute `forecast` (gleiches Format wie der bisherige pyscript-Sensor, zusätzlich `lo`/`hi` = 80-%-Band), `actual`, `vergleich_24h` |
| `sensor.strompreis_prognose_mae_24h` | mittlere Abweichung der letzten 24 h |
| `sensor.strompreis_prognose_mae_7d` | mittlere Abweichung über 7 Tage, Attribute mit allen Kennzahlen und dem Bias je Uhrzeit |
| `sensor.strompreis_prognose_bias_7d` | systematische Abweichung (+ zu hoch, − zu tief) |
| `sensor.strompreis_prognose_mae_naiv_7d` | Vergleichswert „Preis wie am Vortag“ |
| `sensor.strompreis_prognose_guenstigste_stunde` | günstigste Stunde der nächsten 24 h, dazu die 5 günstigsten und 4 teuersten |
| `sensor.strompreis_prognose_status` | Trainingsstand, Rückblick, wichtigste Einflüsse, Fehler |

Für den fairen Vergleich zählt je Stunde die letzte Prognose, die **vor** der
Veröffentlichung des echten Preises (Vortag ca. 12:45 Uhr) erstellt wurde.

## Installation

1. Den Ordner `strompreis_prognose` (mit `config.yaml`, `Dockerfile`, `requirements.txt`
   und `app/`) nach **`/addons/strompreis_prognose`** auf den Pi kopieren, z. B. über
   die App *Samba share* (Freigabe `addons`) oder *Studio Code Server*.
2. **Einstellungen → Apps → App-Store → ⋮ → Nach Updates suchen.**
   Unter **„Lokale Apps“** erscheint „Strompreis-Prognose“.
3. Installieren. Der Pi baut das Image selbst, das dauert beim ersten Mal 5–15 Minuten.
4. Im Tab **Konfiguration** die Postleitzahl eintragen und optional den ENTSO-E-Token.
5. Starten und im Tab **Protokoll** den ersten Durchlauf verfolgen.

Voraussetzung: Die App *Mosquitto broker* läuft (ist bei dir installiert).

## Optionen

| Option | Standard | Bedeutung |
|---|---|---|
| `postleitzahl` | leer | Standort für lokales Wetter; leer = Standort aus Home Assistant |
| `land` | AT | Land für die Postleitzahl-Suche |
| `entsoe_token` | leer | kostenloser Token von transparency.entsoe.eu; ist er gesetzt, kommen Last/Wind/PV von dort |
| `energy_charts` | an | Last/Wind/PV-Prognosen von energy-charts.info (Fraunhofer ISE) holen, wenn kein ENTSO-E-Token gesetzt ist |
| `trainingstage` | 540 | wie viele Tage Historie zum Lernen verwendet werden |
| `prognose_stunden` | 48 | Prognosehorizont ab jetzt |
| `log_level` | info | Detailgrad des Protokolls |

**ENTSO-E-Token:** auf transparency.entsoe.eu registrieren, dann per E-Mail an
transparency@entsoe.eu mit Betreff „Restful API access“ um Zugang bitten. Den Token
findest du danach unter *My Account Settings*.

## Test ohne Netz

```bash
pip install -r requirements.txt
python3 tests/test_offline.py
```

Der Test erzeugt synthetische Preise und Wetterdaten und prüft Training, Rückblick,
Prognose, Vergleich und die MQTT-Ausgabe. Die Werte daraus sagen nichts über die
echte Prognosegüte aus.

## Grenzen

- Gas- und CO₂-Preise fehlen noch (es gibt keine verlässliche kostenlose Quelle).
  Das Modell sieht Preisniveau-Änderungen aber über die letzten 7 Tage.
- Das Wetter im Training stammt aus archivierten Kurzfrist-Prognosen. Für 2 Tage im
  Voraus ist das echte Wetter etwas unsicherer, als das Training annimmt.
- aWATTar erlaubt etwa 100 Abfragen pro Tag. Die App braucht rund 25.
