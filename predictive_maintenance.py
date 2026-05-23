#!/usr/bin/env python3
# =============================================================
# predictive_maintenance.py — NetTwin Predictive Maintenance Engine
#
# Prédit les pannes matérielles sur ESP8266 et Raspberry Pi
# en utilisant Random Forest (cohérent avec ai_engine.py)
#
# Modèle entraîné sur AI4I 2020 avec mapping vers vos capteurs :
#   air_temperature     ← temperature (DHT11 / ESP8266-ENV)
#   process_temperature ← cpu_temp (RPi /sys/class/thermal)
#   rotational_speed    ← rfid_rate (lectures RFID/min)
#   torque              ← cpu_load (RPi /proc/stat)
#   tool_wear           ← uptime_min (uptime en minutes)
#
# Types de pannes détectées :
#   HDF — Heat Dissipation Failure  → température élevée + RFID silencieux
#   TWF — Tool Wear Failure         → uptime trop long sans reset
#   PWF — Power Failure             → chute soudaine d'activité
#   OSF — Overstrain Failure        → surcharge CPU + chaleur combinées
#   RNF — Random Failure            → anomalie multivariée
# =============================================================

import os
import json
import time
import logging
import threading
import numpy as np
import joblib
from datetime import datetime, timedelta
from collections import deque
from influxdb_client import InfluxDBClient
from influxdb_client.client.write_api import SYNCHRONOUS

# ── Configuration ──────────────────────────────────────────────
MODEL_PATH       = "maintenance_model.pkl"
SCALER_PATH      = "maintenance_scaler.pkl"
STATE_FILE       = "dt_state.json"
ALERT_LOG        = "maintenance_alerts.json"

# Seuils physiques (ajustables selon vos boards)
THRESHOLDS = {
    "temperature_warning":  35.0,   # °C — ESP8266 commence à dériver
    "temperature_critical": 45.0,   # °C — risque HDF imminent
    "cpu_temp_warning":     65.0,   # °C — RPi ralentit
    "cpu_temp_critical":    80.0,   # °C — RPi throttle / risque panne
    "cpu_load_warning":     0.75,   # 75% charge CPU
    "uptime_reset_hours":   168,    # 7 jours → recommander reboot
    "rfid_silence_minutes": 10,     # Aucune lecture RFID → anomalie
    "proba_alert":          0.45,   # Seuil probabilité pour alerte
    "proba_critical":       0.70,   # Seuil probabilité pour critique
}

# InfluxDB (doit correspondre à votre config metrics_influx.py)
INFLUX_URL    = os.getenv("INFLUX_URL",    "http://localhost:8086")
INFLUX_TOKEN  = os.getenv("INFLUX_TOKEN",  "your-token-here")
INFLUX_ORG    = os.getenv("INFLUX_ORG",    "nettwin")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "network_metrics")

# Fenêtre glissante pour les features temporelles
WINDOW_SIZE = 10   # 10 dernières mesures par device
POLL_INTERVAL = 30  # secondes entre chaque analyse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [MAINTENANCE] %(levelname)s — %(message)s"
)
log = logging.getLogger("maintenance")


# ══════════════════════════════════════════════════════════════
# Classe principale : MaintenanceEngine
# ══════════════════════════════════════════════════════════════

class MaintenanceEngine:
    """
    Moteur de maintenance prédictive pour les boards ESP8266 et RPi.
    
    Utilise un modèle Random Forest entraîné sur AI4I 2020
    avec 3 sorties simultanées :
      1. Classification binaire  → panne imminente ou non
      2. Régression              → minutes avant panne estimée
      3. Score de dégradation    → 0.0 (sain) → 1.0 (critique)
    """

    def __init__(self):
        self.model        = None
        self.scaler       = None
        self.model_loaded = False

        # Fenêtres glissantes par device_id
        self.history: dict[str, deque] = {}

        # Dernier état connu de chaque device
        self.device_state: dict[str, dict] = {}

        # Alertes actives (non résolues)
        self.active_alerts: dict[str, dict] = {}

        # Client InfluxDB (optionnel — dégradé si absent)
        self.influx_client = None
        self.write_api     = None
        self._init_influx()

        # Charger le modèle
        self._load_model()

        log.info("MaintenanceEngine initialisé.")

    # ── Initialisation ──────────────────────────────────────────

    def _init_influx(self):
        try:
            self.influx_client = InfluxDBClient(
                url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG
            )
            self.write_api = self.influx_client.write_api(write_options=SYNCHRONOUS)
            log.info("InfluxDB connecté.")
        except Exception as e:
            log.warning(f"InfluxDB non disponible : {e}. Mode dégradé activé.")

    def _load_model(self):
        if os.path.exists(MODEL_PATH) and os.path.exists(SCALER_PATH):
            try:
                self.model        = joblib.load(MODEL_PATH)
                self.scaler       = joblib.load(SCALER_PATH)
                self.model_loaded = True
                log.info("Modèle Random Forest chargé.")
            except Exception as e:
                log.error(f"Erreur chargement modèle : {e}")
        else:
            log.warning(
                "Modèle non trouvé. Lancer train_maintenance.py d'abord. "
                "Mode règles-métier activé."
            )

    # ── Mise à jour des données device ──────────────────────────

    def update_device(self, device_id: str, metrics: dict):
        """
        Met à jour les métriques d'un device et déclenche l'analyse.

        Args:
            device_id : identifiant unique du device (ex: "esp1_env", "rpi_edge")
            metrics   : dict avec les clés selon le type de device :
                        ESP8266 → temperature, humidity, uptime_min, rfid_rate
                        RPi     → cpu_temp, cpu_load, uptime_min, ram_pct
        """
        # Horodatage
        metrics["timestamp"] = datetime.utcnow().isoformat()
        metrics["device_id"] = device_id

        # Initialiser la fenêtre si nouveau device
        if device_id not in self.history:
            self.history[device_id] = deque(maxlen=WINDOW_SIZE)

        self.history[device_id].append(metrics)
        self.device_state[device_id] = metrics

        # Analyser si fenêtre suffisamment remplie
        if len(self.history[device_id]) >= 3:
            result = self.analyze(device_id)
            self._handle_result(device_id, result)
            return result

        return None

    # ── Extraction des features ──────────────────────────────────

    def _extract_features(self, device_id: str) -> np.ndarray | None:
        """
        Construit le vecteur de features [5] mappé sur AI4I 2020 :
        [air_temp, process_temp, rfid_rate, cpu_load, uptime_min]
        """
        history = list(self.history[device_id])
        latest  = history[-1]
        device_type = self._detect_device_type(device_id, latest)

        if device_type == "esp_env":
            air_temp      = latest.get("temperature",  25.0)
            process_temp  = latest.get("temperature",  25.0) + 5.0  # estimation board
            rfid_rate     = 0.0   # pas de RFID sur ENV
            cpu_load      = 0.0
            uptime_min    = latest.get("uptime_min", 0.0)

        elif device_type == "esp_rfid":
            air_temp      = latest.get("temperature",  25.0)
            process_temp  = latest.get("temperature",  25.0) + 8.0
            rfid_rate     = latest.get("rfid_rate",    5.0)
            cpu_load      = 0.0
            uptime_min    = latest.get("uptime_min",   0.0)

        elif device_type == "rpi":
            air_temp      = latest.get("temperature",  25.0)   # DHT externe si dispo
            process_temp  = latest.get("cpu_temp",     45.0)
            rfid_rate     = latest.get("rfid_rate",    0.0)
            cpu_load      = latest.get("cpu_load",     0.3) * 100  # → rpm équivalent
            uptime_min    = latest.get("uptime_min",   0.0)

        else:
            # Device générique
            air_temp     = latest.get("temperature",  25.0)
            process_temp = latest.get("cpu_temp",     35.0)
            rfid_rate    = latest.get("rfid_rate",    0.0)
            cpu_load     = latest.get("cpu_load",     0.0) * 100
            uptime_min   = latest.get("uptime_min",   0.0)

        # Normaliser rfid_rate en équivalent RPM (0-3000)
        rfid_rpm = min(rfid_rate * 60, 3000.0)

        # Torque équivalent (charge normalisée 0-100)
        torque_equiv = min(cpu_load, 100.0)

        features = np.array([[
            air_temp,       # air_temperature [K] adapté en °C
            process_temp,   # process_temperature
            rfid_rpm,       # rotational_speed
            torque_equiv,   # torque
            uptime_min,     # tool_wear
        ]], dtype=np.float32)

        return features

    def _detect_device_type(self, device_id: str, metrics: dict) -> str:
        did = device_id.lower()
        if "rfid" in did or "esp2" in did:
            return "esp_rfid"
        if "env"  in did or "esp1" in did or "esp3" in did:
            return "esp_env"
        if "rpi"  in did or "raspberry" in did or "edge" in did:
            return "rpi"
        return "generic"

    # ── Analyse principale ───────────────────────────────────────

    def analyze(self, device_id: str) -> dict:
        """
        Analyse l'état d'un device et retourne un rapport complet.

        Returns:
            dict avec :
              - device_id, timestamp
              - failure_predicted (bool)
              - failure_type (str)
              - failure_proba (float 0-1)
              - degradation_score (float 0-1)
              - time_to_failure_min (float ou None)
              - severity ("ok" | "warning" | "critical")
              - recommendations (list[str])
        """
        result = {
            "device_id":           device_id,
            "timestamp":           datetime.utcnow().isoformat(),
            "failure_predicted":   False,
            "failure_type":        "none",
            "failure_proba":       0.0,
            "degradation_score":   0.0,
            "time_to_failure_min": None,
            "severity":            "ok",
            "recommendations":     [],
            "rule_triggered":      None,
        }

        latest = self.device_state.get(device_id, {})

        # ── Couche 1 : Règles métier (toujours actives) ──────────
        rule_result = self._apply_rules(device_id, latest)
        result.update(rule_result)

        # ── Couche 2 : Random Forest (si modèle disponible) ──────
        if self.model_loaded:
            try:
                features = self._extract_features(device_id)
                if self.scaler:
                    features_scaled = self.scaler.transform(features)
                else:
                    features_scaled = features

                # Prédiction binaire
                ml_failure = bool(self.model["classifier"].predict(features_scaled)[0])
                ml_proba   = float(self.model["classifier"].predict_proba(features_scaled)[0][1])

                # Score de dégradation (régresseur)
                ml_degradation = float(
                    np.clip(self.model["regressor"].predict(features_scaled)[0], 0.0, 1.0)
                )

                # Temps avant panne (minutes)
                ttf_raw = self.model.get("ttf_regressor")
                ttf = float(ttf_raw.predict(features_scaled)[0]) if ttf_raw else None

                # Fusionner ML + règles (prendre le plus pessimiste)
                if ml_proba > result["failure_proba"]:
                    result["failure_proba"] = ml_proba
                if ml_degradation > result["degradation_score"]:
                    result["degradation_score"] = ml_degradation
                if ml_failure and not result["failure_predicted"]:
                    result["failure_predicted"] = True
                    result["failure_type"]      = "ML_PREDICTED"
                if ttf is not None:
                    result["time_to_failure_min"] = max(0.0, ttf)

            except Exception as e:
                log.warning(f"Erreur ML pour {device_id} : {e}. Règles seules utilisées.")

        # ── Couche 3 : Détection de dégradation temporelle ───────
        trend = self._compute_trend(device_id)
        result["trend"] = trend
        if trend["degrading"] and result["degradation_score"] < 0.5:
            result["degradation_score"] = min(result["degradation_score"] + 0.2, 1.0)

        # ── Severity finale ───────────────────────────────────────
        result["severity"] = self._compute_severity(result)

        # ── Recommandations ───────────────────────────────────────
        result["recommendations"] = self._generate_recommendations(device_id, result, latest)

        return result

    # ── Règles métier ────────────────────────────────────────────

    def _apply_rules(self, device_id: str, latest: dict) -> dict:
        """Règles déterministes basées sur les seuils physiques."""
        update = {
            "failure_predicted": False,
            "failure_type":      "none",
            "failure_proba":     0.0,
            "degradation_score": 0.0,
            "rule_triggered":    None,
        }

        temp     = latest.get("temperature",  latest.get("cpu_temp",  0.0))
        cpu_load = latest.get("cpu_load",     0.0)
        uptime   = latest.get("uptime_min",   0.0)
        rfid_r   = latest.get("rfid_rate",    None)

        # HDF — Heat Dissipation Failure
        if temp >= THRESHOLDS["temperature_critical"] or temp >= THRESHOLDS["cpu_temp_critical"]:
            update.update({
                "failure_predicted": True,
                "failure_type":      "HDF",
                "failure_proba":     0.85,
                "degradation_score": 0.8,
                "rule_triggered":    f"HDF: temperature={temp:.1f}°C dépasse seuil critique",
            })
            return update

        if temp >= THRESHOLDS["temperature_warning"] or temp >= THRESHOLDS["cpu_temp_warning"]:
            update.update({
                "failure_proba":     0.50,
                "degradation_score": 0.5,
                "rule_triggered":    f"HDF_WARNING: temperature={temp:.1f}°C",
            })

        # TWF — Tool Wear Failure (uptime trop long)
        if uptime >= THRESHOLDS["uptime_reset_hours"] * 60:
            update.update({
                "failure_predicted": True,
                "failure_type":      "TWF",
                "failure_proba":     max(update["failure_proba"], 0.65),
                "degradation_score": max(update["degradation_score"], 0.6),
                "rule_triggered":    f"TWF: uptime={uptime/60:.1f}h dépasse {THRESHOLDS['uptime_reset_hours']}h",
            })

        # OSF — Overstrain (CPU + chaleur)
        if cpu_load >= THRESHOLDS["cpu_load_warning"] and temp >= THRESHOLDS["temperature_warning"]:
            update.update({
                "failure_predicted": True,
                "failure_type":      "OSF",
                "failure_proba":     max(update["failure_proba"], 0.72),
                "degradation_score": max(update["degradation_score"], 0.65),
                "rule_triggered":    f"OSF: cpu={cpu_load*100:.0f}% + temp={temp:.1f}°C",
            })

        # PWF — Power / RFID silence
        if rfid_r is not None and rfid_r == 0:
            history = list(self.history.get(device_id, []))
            silence = sum(1 for h in history[-5:] if h.get("rfid_rate", -1) == 0)
            if silence >= 3:
                update.update({
                    "failure_predicted": True,
                    "failure_type":      "PWF",
                    "failure_proba":     max(update["failure_proba"], 0.60),
                    "degradation_score": max(update["degradation_score"], 0.55),
                    "rule_triggered":    "PWF: RFID silence > 3 cycles consécutifs",
                })

        return update

    # ── Tendance temporelle ──────────────────────────────────────

    def _compute_trend(self, device_id: str) -> dict:
        """Détecte une tendance à la hausse sur température / CPU."""
        history = list(self.history.get(device_id, []))
        if len(history) < 4:
            return {"degrading": False, "slope_temp": 0.0, "slope_cpu": 0.0}

        temps = [h.get("temperature", h.get("cpu_temp", 0)) for h in history]
        cpus  = [h.get("cpu_load", 0) for h in history]

        n = len(temps)
        x = list(range(n))

        def slope(vals):
            if len(set(vals)) == 1:
                return 0.0
            x_mean = sum(x) / n
            y_mean = sum(vals) / n
            num = sum((x[i] - x_mean) * (vals[i] - y_mean) for i in range(n))
            den = sum((x[i] - x_mean) ** 2 for i in range(n))
            return num / den if den else 0.0

        slope_temp = slope(temps)
        slope_cpu  = slope(cpus)

        degrading = (slope_temp > 0.5) or (slope_cpu > 0.03)

        return {
            "degrading":   degrading,
            "slope_temp":  round(slope_temp, 3),
            "slope_cpu":   round(slope_cpu,  3),
        }

    # ── Severity ─────────────────────────────────────────────────

    def _compute_severity(self, result: dict) -> str:
        proba = result["failure_proba"]
        score = result["degradation_score"]
        if result["failure_predicted"] and (proba >= THRESHOLDS["proba_critical"] or score >= 0.7):
            return "critical"
        if result["failure_predicted"] or proba >= THRESHOLDS["proba_alert"] or score >= 0.4:
            return "warning"
        return "ok"

    # ── Recommandations ───────────────────────────────────────────

    def _generate_recommendations(self, device_id: str, result: dict, latest: dict) -> list:
        recs = []
        ftype = result.get("failure_type", "none")
        temp  = latest.get("temperature", latest.get("cpu_temp", 0))
        uptime = latest.get("uptime_min", 0)

        if ftype == "HDF" or temp >= THRESHOLDS["temperature_warning"]:
            recs.append(f"Vérifier la ventilation autour de {device_id}")
            recs.append("Réduire la fréquence d'envoi MQTT pour diminuer la charge")
        if ftype == "TWF" or uptime >= THRESHOLDS["uptime_reset_hours"] * 60 * 0.8:
            recs.append(f"Planifier un reboot de {device_id} (uptime = {uptime/60:.0f}h)")
        if ftype == "OSF":
            recs.append("Réduire la charge CPU — désactiver les tâches non critiques")
        if ftype == "PWF":
            recs.append("Vérifier l'alimentation et le câblage RFID")
            recs.append("Inspecter le lecteur RFID physiquement")
        if result.get("trend", {}).get("degrading"):
            recs.append("Tendance de dégradation détectée — surveiller de près")
        if result["degradation_score"] >= 0.6:
            recs.append("Envisager le remplacement préventif du board")

        return recs

    # ── Gestion des alertes ───────────────────────────────────────

    def _handle_result(self, device_id: str, result: dict):
        if result is None:
            return

        severity = result.get("severity", "ok")

        if severity in ("warning", "critical"):
            self.active_alerts[device_id] = {
                **result,
                "alerted_at": datetime.utcnow().isoformat(),
            }
            log.warning(
                f"[{severity.upper()}] {device_id} — "
                f"type={result['failure_type']} "
                f"proba={result['failure_proba']:.2f} "
                f"score={result['degradation_score']:.2f}"
            )
            self._save_alert(result)
            self._write_to_influx(result)
            self._update_dt_state(device_id, result)

        elif device_id in self.active_alerts:
            log.info(f"[RESOLVED] {device_id} — état revenu normal.")
            del self.active_alerts[device_id]
            self._update_dt_state(device_id, result)

    def _save_alert(self, result: dict):
        alerts = []
        if os.path.exists(ALERT_LOG):
            try:
                with open(ALERT_LOG) as f:
                    alerts = json.load(f)
            except Exception:
                pass
        alerts.append(result)
        alerts = alerts[-500:]  # garder les 500 dernières
        with open(ALERT_LOG, "w") as f:
            json.dump(alerts, f, indent=2)

    def _write_to_influx(self, result: dict):
        if self.write_api is None:
            return
        try:
            from influxdb_client import Point
            point = (
                Point("maintenance_prediction")
                .tag("device_id",    result["device_id"])
                .tag("severity",     result["severity"])
                .tag("failure_type", result["failure_type"])
                .field("failure_proba",      result["failure_proba"])
                .field("degradation_score",  result["degradation_score"])
                .field("failure_predicted",  int(result["failure_predicted"]))
            )
            if result.get("time_to_failure_min") is not None:
                point = point.field("time_to_failure_min", result["time_to_failure_min"])
            self.write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=point)
        except Exception as e:
            log.debug(f"InfluxDB write error : {e}")

    def _update_dt_state(self, device_id: str, result: dict):
        """Met à jour dt_state.json avec l'état de maintenance."""
        try:
            state = {}
            if os.path.exists(STATE_FILE):
                with open(STATE_FILE) as f:
                    state = json.load(f)

            if "maintenance" not in state:
                state["maintenance"] = {}

            state["maintenance"][device_id] = {
                "severity":           result["severity"],
                "failure_type":       result["failure_type"],
                "failure_proba":      round(result["failure_proba"], 3),
                "degradation_score":  round(result["degradation_score"], 3),
                "time_to_failure_min": result.get("time_to_failure_min"),
                "last_updated":       result["timestamp"],
            }

            with open(STATE_FILE, "w") as f:
                json.dump(state, f, indent=2)

        except Exception as e:
            log.error(f"Erreur mise à jour dt_state.json : {e}")

    # ── API publique ─────────────────────────────────────────────

    def get_health_summary(self) -> dict:
        """Retourne un résumé de santé de tous les devices."""
        summary = {
            "timestamp":      datetime.utcnow().isoformat(),
            "total_devices":  len(self.device_state),
            "critical_count": 0,
            "warning_count":  0,
            "ok_count":       0,
            "devices":        {},
            "network_health_score": 1.0,
        }

        for did, alert in self.active_alerts.items():
            sev = alert.get("severity", "ok")
            if sev == "critical":
                summary["critical_count"] += 1
            elif sev == "warning":
                summary["warning_count"]  += 1

        ok_count = len(self.device_state) - len(self.active_alerts)
        summary["ok_count"] = max(0, ok_count)

        for did in self.device_state:
            if did in self.active_alerts:
                summary["devices"][did] = self.active_alerts[did].get("severity", "warning")
            else:
                summary["devices"][did] = "ok"

        n = len(self.device_state)
        if n > 0:
            penalty = (summary["critical_count"] * 0.4 + summary["warning_count"] * 0.15) / n
            summary["network_health_score"] = round(max(0.0, 1.0 - penalty), 2)

        return summary

    def get_active_alerts(self) -> list:
        return list(self.active_alerts.values())

    # ── Boucle de polling InfluxDB ───────────────────────────────

    def start_polling(self):
        """Lance la boucle de polling en arrière-plan."""
        thread = threading.Thread(target=self._poll_loop, daemon=True)
        thread.start()
        log.info(f"Polling démarré (interval={POLL_INTERVAL}s).")

    def _poll_loop(self):
        while True:
            try:
                self._poll_influx()
            except Exception as e:
                log.error(f"Erreur polling : {e}")
            time.sleep(POLL_INTERVAL)

    def _poll_influx(self):
        """Lit les dernières métriques depuis InfluxDB."""
        if self.influx_client is None:
            return

        query_api = self.influx_client.query_api()
        query = f'''
            from(bucket: "{INFLUX_BUCKET}")
              |> range(start: -5m)
              |> filter(fn: (r) => r._measurement == "env_sensor" or r._measurement == "bandwidth")
              |> last()
        '''
        try:
            tables = query_api.query(query, org=INFLUX_ORG)
            device_data: dict[str, dict] = {}

            for table in tables:
                for record in table.records:
                    did = record.values.get("device_id", record.values.get("host", "unknown"))
                    if did not in device_data:
                        device_data[did] = {}
                    device_data[did][record.get_field()] = record.get_value()

            for did, metrics in device_data.items():
                self.update_device(did, metrics)

        except Exception as e:
            log.debug(f"Erreur requête InfluxDB : {e}")


# ══════════════════════════════════════════════════════════════
# Point d'entrée standalone (test / debug)
# ══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    engine = MaintenanceEngine()

    # Simulation de données de test sans matériel physique
    print("\n=== Test MaintenanceEngine ===\n")

    # Scénario 1 : ESP normal
    print("--- ESP1-ENV normal ---")
    r = engine.update_device("esp1_env", {
        "temperature": 28.5,
        "humidity":    62.0,
        "uptime_min":  1440,
        "rfid_rate":   0.0,
    })
    if r:
        print(f"  severity={r['severity']}  score={r['degradation_score']:.2f}  type={r['failure_type']}")

    # Scénario 2 : ESP surchauffe
    print("\n--- ESP2-RFID surchauffe ---")
    for temp in [36, 38, 42, 46]:
        engine.update_device("esp2_rfid", {
            "temperature": temp,
            "uptime_min":  720,
            "rfid_rate":   2.0 if temp < 43 else 0.0,
        })
    r = engine.update_device("esp2_rfid", {
        "temperature": 48.0,
        "uptime_min":  725,
        "rfid_rate":   0.0,
    })
    if r:
        print(f"  severity={r['severity']}  proba={r['failure_proba']:.2f}  type={r['failure_type']}")
        for rec in r["recommendations"]:
            print(f"  → {rec}")

    # Scénario 3 : RPi surcharge
    print("\n--- RPi-Edge surcharge ---")
    r = engine.update_device("rpi_edge", {
        "cpu_temp":    77.0,
        "cpu_load":    0.85,
        "uptime_min":  12000,
        "temperature": 33.0,
    })
    if r:
        print(f"  severity={r['severity']}  proba={r['failure_proba']:.2f}  type={r['failure_type']}")
        for rec in r["recommendations"]:
            print(f"  → {rec}")

    print("\n=== Health Summary ===")
    summary = engine.get_health_summary()
    print(json.dumps(summary, indent=2))