# PV-Prognose (Home-Assistant-App)

Lernende Prognose der PV-Erzeugung. Die App holt mehrere Wettermodelle über Open-Meteo
(ohne Anmeldung) und optional Solcast, vergleicht jede Quelle Tag für Tag mit deiner
echten Erzeugung und mischt daraus eine korrigierte Prognose. Ergebnisse gehen per MQTT
an Home Assistant.

## Was sie macht

| Schritt | Wann |
|---|---|
| Einstrahlung auf deine Modulebene aus 4 Wettermodellen holen (Open-Meteo: ICON, ECMWF, Météo-France, GFS) und in kWh umrechnen | jede Stunde um :04 |
| Solcast-Prognose holen, wenn ein API-Key gesetzt ist | einige Male am Tag (Standard 6, Hobby-Konto erlaubt 10) |
| Echte Erzeugung je Stunde aus dem Zähler-Sensor in Home Assistant lesen | jede Stunde |
| Je Quelle einen Korrekturfaktor und ein Gewicht aus den letzten 21 Tagen lernen | jede Stunde |
| Gewichtete Mischung für heute, morgen und übermorgen melden | jede Stunde |

**Lernen:** Bewertet wird je Tag, was eine Quelle mindestens 6 Stunden vorher vorhergesagt
hat. Der Korrekturfaktor gleicht systematische Fehler aus (Modell zu hoch oder zu tief,
Verluste deiner Anlage). Das Gewicht ist umgekehrt proportional zum quadratischen
Tagesfehler: Wer gut trifft, zählt mehr. Tage, an denen fast nichts erzeugt wurde,
obwohl alle Quellen Sonne sahen (Schnee auf den Modulen, Abschaltung), zählen nicht.

**Die ersten Tage:** Die App lernt nur aus Prognosen, die sie selbst gespeichert hat.
Bis eine Quelle 3 bewertbare Tage hat, gilt Faktor 1 und alle Quellen zählen gleich.
Nach 1 bis 2 Wochen sind Faktoren und Gewichte brauchbar.

## Sensoren

Gerät **„PV-Prognose“**:

| Sensor | Inhalt |
|---|---|
| `sensor.pv_prognose_leistung_jetzt` | mittlere Leistung der laufenden Stunde (W); Attribute `watts` (je Stunde, für Dashboards), `prognose` (48 h mit Spanne `lo`/`hi`), `quellen_jetzt` |
| `sensor.pv_prognose_leistung_naechste_stunde` | mittlere Leistung der nächsten Stunde (W) |
| `sensor.pv_prognose_heute` | bisher erzeugt + Prognose für den Rest des Tages (kWh); Attribute je Quelle |
| `sensor.pv_prognose_heute_rest` | noch zu erwarten heute (kWh) |
| `sensor.pv_prognose_morgen` | Prognose morgen (kWh); Attribute `spanne_min`/`spanne_max` und je Quelle |
| `sensor.pv_prognose_uebermorgen` | Prognose übermorgen (kWh) |
| `sensor.pv_prognose_abweichung_7d` | mittlerer Tagesfehler der Mischung über die letzten 7 bewerteten Tage (kWh); Attribute: Fehler je Quelle und des Vergleichs-Sensors |
| `sensor.pv_prognose_status` | Gewichte, Korrekturfaktoren, ausgeschlossene Tage, Warnungen |

## Installation

1. **Einstellungen → Apps → App-Store → ⋮ → Repositories**:
   `https://github.com/Holzifr/ha-strompreis-prognose` (falls noch nicht eingetragen).
2. **⋮ → Nach Updates suchen**, dann „PV-Prognose“ installieren.
3. Im Tab **Konfiguration** die Dachflächen prüfen, starten und im **Protokoll** den
   ersten Durchlauf ansehen.

Voraussetzung: Die App *Mosquitto broker* läuft.

## Optionen

| Option | Standard | Bedeutung |
|---|---|---|
| `flaechen` | Dach, 7°, 180°, 8,82 kWp | je Fläche Name, Neigung (0 = flach), Azimut (90 = Ost, 180 = Süd, 270 = West) und kWp. Ein Balkonkraftwerk als eigene Fläche eintragen, wenn es im Ist-Sensor mitgezählt wird |
| `wechselrichter_kw` | 0 | Obergrenze der Wechselrichter-Leistung, 0 = keine |
| `modelle` | 4 Modelle | Wettermodelle von Open-Meteo |
| `ist_sensor` | `sensor.evcc_pv_energy` | Zähler der erzeugten Energie (kWh, Wh oder MWh, steigend) |
| `vergleich_sensor` | `sensor.energy_production_today` | optional: Tagesprognose eines anderen Dienstes (z. B. Forecast.Solar), wird jeden Morgen um 5 Uhr gemerkt und zum Vergleich ausgewertet |
| `solcast_api_key` | leer | optional, kostenloses Hobby-Konto auf solcast.com |
| `solcast_site_ids` | leer | Resource-ID(s) der Dachfläche(n) bei Solcast, mit Komma getrennt |
| `solcast_abrufe_pro_tag` | 6 | verteilt zwischen 5 und 17 Uhr |
| `lerntage` | 21 | wie viele Tage für Faktoren und Gewichte zählen |

## Test ohne Netz

```bash
python3 tests/test_offline.py
```

Simuliert 30 Tage mit drei Quellen unterschiedlicher Güte und einem Schneetag und
prüft Lernen, Mischung und Ausgabe. Die Zahlen daraus sagen nichts über die echte Güte.

## Grenzen

- Die App sieht nur, was die Wettermodelle sehen. Hochnebel trifft auch die Mischung
  oft nicht, sie lernt aber, welchem Modell sie bei dir am meisten trauen kann.
- Schnee auf den Modulen erkennt sie erst im Nachhinein und lässt den Tag aus dem
  Lernen heraus. Die Prognose für den Tag selbst bleibt zu hoch.
- Die Verlaufsdatenbank von Home Assistant hält bei dir 10 Tage: Fällt die App länger
  aus, fehlen ihr die Ist-Werte dieser Zeit.
