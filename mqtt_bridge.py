#!/usr/bin/env python3
# =============================================================
# mqtt_bridge.py — MQTT -> shared_state bridge
# Listens to SmartGuard topics and updates state
# Runs on PC Controller (192.168.1.100)
#
# FIXES :
#   - Lecture temperature/humidity (au lieu de temp/hum)
#   - Souscription séparée (évite la boucle reconnexion)
#   - Reconnexion stable avec reconnect_delay_set
#   - MaintenanceEngine intégré pour santé physique boards
# =============================================================

import json, time, sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import paho.mqtt.client as mqtt
from config import MQTT_BROKER, MQTT_PORT, TEMP_THRESHOLD, HUM_MIN, HUM_MAX, RFID_AUTHORIZED
from shared_state import (
    read_state, write_state, add_alert,
    update_mqtt_env, update_mqtt_rfid
)

# ── MaintenanceEngine ─────────────────────────────────────────
from predictive_maintenance import MaintenanceEngine
engine = MaintenanceEngine()


# =============================================================
# CALLBACKS
# =============================================================

def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print(f"[mqtt_bridge] Connected to broker {MQTT_BROKER}:{MQTT_PORT}")

        # Souscriptions séparées pour éviter la boucle de reconnexion
        client.subscribe("smartguard/env")
        client.subscribe("smartguard/rfid")
        client.subscribe("smartguard/maintenance")
        client.subscribe("smartguard/cmd/led_temp")
        client.subscribe("smartguard/cmd/led_hum")
        client.subscribe("smartguard/cmd/rfid")
        print("[mqtt_bridge] Subscribed to smartguard topics")
    else:
        print(f"[mqtt_bridge] Connection failed rc={rc}")


def on_disconnect(client, userdata, rc):
    if rc != 0:
        print(f"[mqtt_bridge] Unexpected disconnect rc={rc} — reconnexion dans 5s...")


def on_message(client, userdata, msg):
    topic   = msg.topic
    payload = msg.payload.decode("utf-8", errors="ignore").strip()
    print(f"[mqtt_bridge] {topic} -> {payload}")

    # ── smartguard/env ────────────────────────────────────────
    if topic == "smartguard/env":
        try:
            data = json.loads(payload)

            # Accepte les deux formats : temperature ET temp
            temp   = float(data.get("temperature", data.get("temp", 0)))
            hum    = float(data.get("humidity",    data.get("hum",  0)))
            uptime = float(data.get("uptime_min",  0))
            rssi   = int(data.get("rssi", 0))

            led_temp = "ON" if temp > TEMP_THRESHOLD else "OFF"
            led_hum  = "ON" if (hum < HUM_MIN or hum > HUM_MAX) else "OFF"

            update_mqtt_env(temp, hum, led_temp, led_hum)

            # Alertes réseau
            if temp > 35:
                add_alert("HIGH_TEMP",
                    f"Critical temperature: {temp}C (threshold 35C)", "HIGH")
            if hum > 90:
                add_alert("HIGH_HUMIDITY",
                    f"Critical humidity: {hum}% (threshold 90%)", "MEDIUM")

            # Log uptime
            if uptime > 0:
                print(f"[mqtt_bridge] uptime={uptime:.1f}min rssi={rssi}dBm")

            # ── Maintenance prédictive ESP1-ENV ───────────────
            device_id = data.get("device", "esp1_dht")
            result = engine.update_device(device_id, {
                "temperature": temp,
                "humidity":    hum,
                "uptime_min":  uptime,
                "rssi":        rssi,
            })
            if result and result.get("severity") != "ok":
                print(f"[MAINTENANCE] {device_id} → "
                      f"severity={result['severity']} "
                      f"type={result['failure_type']} "
                      f"proba={result['failure_proba']:.2f}")
                add_alert(
                    f"MAINTENANCE_{result['failure_type']}",
                    f"{device_id}: {result.get('rule_triggered', result['failure_type'])} "
                    f"(score={result['degradation_score']:.2f})",
                    "CRITICAL" if result['severity'] == "critical" else "HIGH"
                )

        except Exception as e:
            print(f"[mqtt_bridge] ENV parse error: {e}")

    # ── smartguard/rfid ───────────────────────────────────────
    elif topic == "smartguard/rfid":
        try:
            data   = json.loads(payload)
            uid    = str(data.get("uid", "")).strip().upper()
            name   = RFID_AUTHORIZED.get(uid, "UNKNOWN")
            status = "GRANTED" if name != "UNKNOWN" else "DENIED"

            update_mqtt_rfid(uid, status, name)

            if status == "DENIED":
                add_alert("RFID_DENIED",
                    f"Access denied - UID: {uid}", "MEDIUM")
            else:
                print(f"[mqtt_bridge] Access granted: {name} ({uid})")

            # ── Maintenance prédictive ESP2-RFID ──────────────
            device_id = data.get("device", "esp2_rfid")
            uptime    = float(data.get("uptime_min", 0))
            rssi      = int(data.get("rssi", 0))
            rfid_rate = float(data.get("rfid_rate", 0))
            free_heap = int(data.get("free_heap", 0))

            if uptime > 0 or rfid_rate > 0:
                result = engine.update_device(device_id, {
                    "uptime_min": uptime,
                    "rssi":       rssi,
                    "rfid_rate":  rfid_rate,
                    "free_heap":  free_heap,
                })
                if result and result.get("severity") != "ok":
                    print(f"[MAINTENANCE] {device_id} → "
                          f"severity={result['severity']} "
                          f"type={result['failure_type']} "
                          f"proba={result['failure_proba']:.2f}")
                    add_alert(
                        f"MAINTENANCE_{result['failure_type']}",
                        f"{device_id}: {result.get('rule_triggered', result['failure_type'])} "
                        f"(score={result['degradation_score']:.2f})",
                        "CRITICAL" if result['severity'] == "critical" else "HIGH"
                    )

        except Exception as e:
            print(f"[mqtt_bridge] RFID parse error: {e}")

    # ── smartguard/maintenance ────────────────────────────────
    elif topic == "smartguard/maintenance":
        try:
            data      = json.loads(payload)
            device_id = data.get("device", "unknown")

            print(f"[mqtt_bridge] MAINTENANCE data from {device_id}")

            result = engine.update_device(device_id, data)

            if result:
                severity = result.get("severity", "ok")
                print(f"[MAINTENANCE] {device_id} → "
                      f"severity={severity} "
                      f"type={result['failure_type']} "
                      f"proba={result['failure_proba']:.2f} "
                      f"score={result['degradation_score']:.2f}")

                if severity in ("warning", "critical"):
                    add_alert(
                        f"MAINTENANCE_{result['failure_type']}",
                        f"{device_id}: {result.get('rule_triggered', result['failure_type'])} "
                        f"(score={result['degradation_score']:.2f})",
                        "CRITICAL" if severity == "critical" else "HIGH"
                    )

                    for rec in result.get("recommendations", []):
                        print(f"  → {rec}")

                    summary = engine.get_health_summary()
                    print(f"[MAINTENANCE] Health Score: {summary['network_health_score']} "
                          f"| Critical: {summary['critical_count']} "
                          f"| Warning: {summary['warning_count']}")

        except Exception as e:
            print(f"[mqtt_bridge] MAINTENANCE parse error: {e}")

    # ── smartguard/cmd/* ──────────────────────────────────────
    elif topic.startswith("smartguard/cmd/"):
        cmd   = topic.split("/")[-1]
        state = read_state()
        state.setdefault("mqtt_data", {}).setdefault("leds", {})
        if cmd == "led_temp":
            state["mqtt_data"]["leds"]["led_temp"] = payload
        elif cmd == "led_hum":
            state["mqtt_data"]["leds"]["led_hum"] = payload
        elif cmd == "rfid":
            state["mqtt_data"]["last_rfid_status"] = payload
        write_state(state)


# =============================================================
# MAIN
# =============================================================

def main():
    client = mqtt.Client(client_id="dt_mqtt_bridge")
    client.on_connect    = on_connect
    client.on_message    = on_message
    client.on_disconnect = on_disconnect

    client.reconnect_delay_set(min_delay=2, max_delay=30)

    print(f"[mqtt_bridge] Connecting to {MQTT_BROKER}:{MQTT_PORT}...")
    try:
        client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
        client.loop_forever()
    except KeyboardInterrupt:
        print("[mqtt_bridge] Stopped")
        client.disconnect()
    except Exception as e:
        print(f"[mqtt_bridge] Error: {e}")
        time.sleep(5)
        main()


if __name__ == "__main__":
    main()