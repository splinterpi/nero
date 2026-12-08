#!/usr/bin/env python3
"""
Sense HAT → MQTT publisher with:
- All sensors: temp, humidity, pressure, orientation, compass, accelerometer, gyroscope
- Home Assistant MQTT discovery for all sensors
- Rolling logs with random jitter
- Single JSON payload OR multi-topic
- Dynamic CPU-based temperature correction
- OTA remote configuration reload (MQTT)
- Systemd-ready continuous loop
- MQTT Last Will & Testament (LWT) for online/offline status
- LED matrix control with pixel scenes, effects, HA scene select
"""

import os
import json
import time
import random
import signal
import datetime
import logging
import configparser
from logging.handlers import RotatingFileHandler

import paho.mqtt.client as mqtt
from sense_hat import SenseHat

# ------------------ Paths ------------------
CONFIG_FILE = "/etc/sensehat-mqtt.conf"
LOG_FILE = "/var/log/sensehat-mqtt/sensehat_mqtt.log"
SCENES_FILE = "/etc/sensehat-scenes.json"

# ------------------ Logging ------------------
logger = logging.getLogger("sensehat")
logger.setLevel(logging.INFO)
handler = RotatingFileHandler(LOG_FILE, maxBytes=5*1024*1024, backupCount=5)
formatter = logging.Formatter("%(asctime)s %(levelname)s: %(message)s")
handler.setFormatter(formatter)
logger.addHandler(handler)

# ------------------ Global Variables ------------------
config = {}
sense = SenseHat()
running = True
SCENES = {}  # scene_name -> { "type": "pixels", "pixels": [...] }

# ------------------ Config Loader ------------------
def load_config(path):
    parser = configparser.ConfigParser()
    parser.read(path)

    def get(section, key, default, cast=str):
        try:
            value = parser.get(section, key)
            if cast == bool:
                return value.lower() in ("1", "yes", "true", "on")
            return cast(value)
        except:
            return default

    return {
        "mqtt_host": get("mqtt", "host", "localhost"),
        "mqtt_port": get("mqtt", "port", 1883, int),
        "mqtt_username": get("mqtt", "username", None),
        "mqtt_password": get("mqtt", "password", None),
        "mqtt_client_id": get("mqtt", "client_id", "sensehat_publisher"),

        "single_payload": get("publish", "single_payload", True, bool),
        "state_topic": get("publish", "state_topic", "sensehat/sensor"),
        "publish_interval": get("publish", "publish_interval", 60, int),
        "jitter_max": get("publish", "jitter_max", 5, int),

        # Sensors
        "enable_temperature": get("sensors", "enable_temperature", True, bool),
        "enable_humidity": get("sensors", "enable_humidity", True, bool),
        "enable_pressure": get("sensors", "enable_pressure", True, bool),
        "enable_orientation": get("sensors", "enable_orientation", False, bool),
        "enable_compass": get("sensors", "enable_compass", False, bool),
        "enable_accelerometer": get("sensors", "enable_accelerometer", False, bool),
        "enable_gyroscope": get("sensors", "enable_gyroscope", False, bool),

        # Light / LED matrix
        "enable_light": get("light", "enable_light", True, bool),
        "light_topic": get("light", "light_topic", "sensehat/light"),

        # Temperature correction
        "enable_temperature_correction": get("temperature", "enable_temperature_correction", False, bool),
        "temp_correction_factor": get("temperature", "temp_correction_factor", 0.8, float),

        # Home Assistant discovery
        "ha_discovery": get("discovery", "enabled", True, bool),
        "ha_prefix": get("discovery", "prefix", "homeassistant"),

        # OTA
        "enable_ota_reload": get("ota", "enable_ota_reload", True, bool),
        "ota_reload_topic": get("ota", "ota_reload_topic", "sensehat/config/reload"),
    }

config = load_config(CONFIG_FILE)

# ------------------ CPU Temperature ------------------
def get_cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp","r") as f:
            return int(f.read()) / 1000.0
    except:
        return None

# ------------------ Read Sensors ------------------
def read_sensors():
    data = {}

    if config["enable_temperature"]:
        raw = sense.get_temperature()
        if config["enable_temperature_correction"]:
            cpu_t = get_cpu_temp()
            if cpu_t:
                raw = raw - (cpu_t - raw) * config["temp_correction_factor"]
        data["temperature"] = round(raw, 2)

    if config["enable_humidity"]:
        data["humidity"] = round(sense.get_humidity(), 2)

    if config["enable_pressure"]:
        data["pressure"] = round(sense.get_pressure(), 2)

    if config["enable_orientation"]:
        data["orientation"] = sense.get_orientation()

    if config["enable_compass"]:
        data["compass"] = sense.get_compass_raw()

    if config["enable_accelerometer"]:
        data["accelerometer"] = sense.get_accelerometer_raw()

    if config["enable_gyroscope"]:
        data["gyroscope"] = sense.get_gyroscope_raw()

    data["timestamp"] = datetime.datetime.utcnow().isoformat() + "Z"
    return data

# ------------------ Scenes ------------------
def load_scenes():
    global SCENES
    try:
        if os.path.exists(SCENES_FILE):
            with open(SCENES_FILE, "r") as f:
                SCENES = json.load(f)
            logger.info(f"Loaded {len(SCENES)} scenes from disk.")
        else:
            SCENES = {}
    except Exception as e:
        logger.error(f"Failed to load scenes: {e}")
        SCENES = {}

def save_scenes():
    try:
        with open(SCENES_FILE, "w") as f:
            json.dump(SCENES, f, indent=2)
        logger.info("Scenes persisted to disk.")
    except Exception as e:
        logger.error(f"Failed to save scenes: {e}")

# Load scenes at startup
load_scenes()


# ------------------ Light Controller ------------------
class LightController:
    def __init__(self, mqtt_client):
        self.client = mqtt_client
        self.current_rgb = (255, 255, 255)
        self.current_brightness = 1.0
        self.current_effect = "solid"
        self.effect_running = None
        self.effect_timer = 0
        self.flash_state = False

    # --- LED Matrix ---
    def set_led_matrix(self, rgb=None, brightness=1.0, clear=False):
        logger.info(f"LED Matrix: rgb: {rgb}, brightness: {brightness}, clear: {clear}")
        if clear:
            sense.clear()
            return

        if rgb:
            r = int(rgb[0] * brightness)
            g = int(rgb[1] * brightness)
            b = int(rgb[2] * brightness)
            sense.clear(r, g, b)

    # --- Apply and update effects (solid, flash, blink) ---
    def stop_effect(self):
        """Stop periodic effect updates without changing the current display."""
        self.effect_running = None
        self.flash_state = False

    def apply_effect(self, effect, rgb=None, brightness=1.0, interval=0.5):
        """Start an effect. Repeated animation is handled by update_effect()."""
        logger.info(
            f"Apply Effect: effect: {effect}, rgb: {rgb}, "
            f"brightness: {brightness}, interval: {interval}"
        )

        if effect == "solid":
            self.stop_effect()
            self.set_led_matrix(rgb=rgb, brightness=brightness)

        elif effect in ("flash", "blink"):
            # Only initialise when starting or changing the effect. The main
            # loop will handle subsequent on/off transitions.
            if self.effect_running != effect:
                self.effect_running = effect
                self.effect_interval = max(0.05, float(interval))
                self.flash_state = True
                self.effect_timer = time.monotonic()
                self.set_led_matrix(rgb=rgb, brightness=brightness)

    def update_effect(self):
        """Advance a running effect; called frequently by the main loop."""
        if self.effect_running not in ("flash", "blink"):
            return

        now = time.monotonic()
        if now - self.effect_timer < self.effect_interval:
            return

        self.flash_state = not self.flash_state

        if self.flash_state:
            self.set_led_matrix(
                rgb=self.current_rgb,
                brightness=self.current_brightness
            )
        else:
            self.set_led_matrix(clear=True)

        self.effect_timer = now

    # --- Publish Light State to MQTT ---
    def publish_state(self, state="ON", color=None, effect="solid"):
        payload = {"state": state}
        if color:
            payload.update({
                "brightness": int(self.current_brightness * 255),
                "color_mode": "rgb",
                "color": {"r": color[0], "g": color[1], "b": color[2]},
                "effect": effect
            })
        self.client.publish(f"{config['light_topic']}/state", json.dumps(payload), retain=True)

    # --- Handle incoming light payloads ---
    def handle_payload(self, payload):
        logger.info(f"Light payload: {payload}")
        # --- Load Scene ---
        if "load_scene" in payload:
            scene_name = payload["load_scene"]
            logger.info(f"Loading scene: {scene_name}")

            if scene_name in SCENES:
                scene_data = SCENES[scene_name]
                if scene_data.get("type") == "pixels":
                    self.stop_effect()
                    pixel_tuples = scene_data["pixels"]
                    sense.set_pixels(pixel_tuples)
                    self.publish_state("ON")
                else:
                    logger.warning(f"Scene '{scene_name}' has unknown type: {scene_data.get('type')}")
            else:
                logger.warning(f"Scene '{scene_name}' not found")
        # --- Scene Deletion ---
        if "delete_scene" in payload:
            names = payload["delete_scene"]
            if isinstance(names, str):
                names = [names]
            deleted = 0
            for name in names:
                if name in SCENES:
                    del SCENES[name]
                    deleted += 1
            if deleted:
                save_scenes()
                publish_discovery(self.client)
                logger.info(f"Deleted {deleted} scene(s): {names}")
            return

        # --- Pixels mode (apply + optional save) ---
        if "pixels" in payload:
            self.stop_effect()
            try:
                pixels = payload["pixels"]
                pixel_tuples = [(p["r"], p["g"], p["b"]) for p in pixels]
                sense.set_pixels(pixel_tuples)
            except Exception:
                logger.error("Invalid pixel payload received.")
                return

            # Optional save
            scene_name = payload.get("save_scene")
            if isinstance(scene_name, str) and scene_name.strip():
                SCENES[scene_name] = {"type": "pixels", "pixels": pixel_tuples}
                logger.info(f"Saved scene: {scene_name}")
                save_scenes()
                publish_discovery(self.client)

            self.publish_state("ON")
            return

        # --- Brightness ---
        if "brightness" in payload:
            self.current_brightness = payload["brightness"] / 255.0

        # --- Effects --
        if "effect" in payload:
            self.current_effect = payload["effect"]

        # --- Solid color mode ---
        if "color" in payload:
            color = payload["color"]
            r, g, b = color.get("r", 255), color.get("g", 255), color.get("b", 255)
            self.current_rgb = (r, g, b)

        # --- State on/off ---
        state = payload.get("state", "").lower()
        if state == "off":
            self.stop_effect()
            self.set_led_matrix(clear=True)
            self.publish_state("OFF")
        elif state == "on":
            self.apply_effect(effect=self.current_effect, rgb=self.current_rgb, brightness=self.current_brightness)
            self.publish_state("ON", color=self.current_rgb, effect=self.current_effect)

# ------------------ Home Assistant Discovery ------------------
def ha_sensor_config(uid, name, device_class, unit, state_class, sensor_key):
    topic = (
        f"{config['state_topic']}/state"
        if config["single_payload"]
        else f"{config['state_topic']}/{sensor_key}"
    )
    payload = {
        "name": name,
        "unique_id": uid,
        "state_topic": topic,
        "device_class": device_class if device_class != "none" else None,
        "unit_of_measurement": unit if unit != "none" else None,
        "state_class": state_class,
        "value_template": f"{{{{ value_json.{sensor_key} }}}}",
        "device": {
            "identifiers": ["sensehat_001"],
            "manufacturer": "Raspberry Pi Foundation",
            "model": "Sense HAT",
            "name": "Sense HAT"
        }
    }
    return {k:v for k,v in payload.items() if v is not None}


def publish_discovery(client):
    if not config["ha_discovery"]:
        return

    # --- Sensors ---
    sensors = []
    if config["enable_temperature"]:
        sensors.append(("sensehat_temp","SenseHat Temperature","temperature","°C","measurement","temperature"))
    if config["enable_humidity"]:
        sensors.append(("sensehat_humidity","SenseHat Humidity","humidity","%","measurement","humidity"))
    if config["enable_pressure"]:
        sensors.append(("sensehat_pressure","SenseHat Pressure","pressure","hPa","measurement","pressure"))
    if config["enable_orientation"]:
        sensors.append(("sensehat_orientation","SenseHat Orientation","none","degrees","measurement","orientation"))
    if config["enable_compass"]:
        sensors.append(("sensehat_compass","SenseHat Compass","none","degrees","measurement","compass"))
    if config["enable_accelerometer"]:
        sensors.append(("sensehat_accelerometer","SenseHat Accelerometer","none","m/s²","measurement","accelerometer"))
    if config["enable_gyroscope"]:
        sensors.append(("sensehat_gyroscope","SenseHat Gyroscope","none","°/s","measurement","gyroscope"))

    for uid,name,device_class,unit,state_class,key in sensors:
        payload = ha_sensor_config(uid,name,device_class,unit,state_class,key)
        topic = f"{config['ha_prefix']}/sensor/{uid}/config"
        client.publish(topic,json.dumps(payload),retain=True)
        logger.info(f"HA discovery published: {topic}")

    # --- Light Entity (Select + RGB Light) ---
    if config["enable_light"]:
        uid = "sensehat_matrix"
        topic = f"{config['ha_prefix']}/light/{uid}/config"
        payload = {
            "name": "SenseHAT LED Matrix",
            "unique_id": uid,
            "schema": "json",
            "command_topic": f"{config['light_topic']}/set",
            "state_topic": f"{config['light_topic']}/state",
            "brightness": True,
            "color_mode": True,
            "supported_color_modes": ["rgb"],
            "effect": True,
            "effect_list": ["solid","flash","blink"],
            "device": {
                "identifiers": ["sensehat_001"],
                "manufacturer": "Raspberry Pi Foundation",
                "model": "Sense HAT",
                "name": "Sense HAT"
            }
        }
        client.publish(topic, json.dumps(payload), retain=True)
        logger.info(f"HA light discovery published: {topic}")

        # --- Scene select entity ---
        scene_topic = f"{config['ha_prefix']}/select/sensehat_scene/config"
        scene_payload = {
            "name": "SenseHAT Scene",
            "unique_id": "sensehat_scene",
            "command_topic": f"{config['light_topic']}/set",
            "options": sorted(SCENES.keys()),
            "value_template": "{{ value_json.scene }}",
            "command_template": '{"load_scene":"{{ value }}"}',
            "device": {
                "identifiers": ["sensehat_001"],
                "manufacturer": "Raspberry Pi Foundation",
                "model": "Sense HAT",
                "name": "Sense HAT"
            }
        }
        client.publish(scene_topic, json.dumps(scene_payload), retain=True)
        logger.info(f"HA scene select published: {scene_topic}")


# ------------------ Publish Sensor Readings ------------------
def publish_readings(client):
    data = read_sensors()

    if config["single_payload"]:
        topic = f"{config['state_topic']}/state"
        client.publish(topic,json.dumps(data),retain=True)
        logger.info(f"Published single payload: {data}")
    else:
        for key,value in data.items():
            topic = f"{config['state_topic']}/{key}"
            client.publish(topic,json.dumps({"value":value}),retain=True)
            logger.info(f"Published {key}: {value}")


# ------------------ OTA Reload ------------------
def reload_config(client):
    global config
    logger.info("OTA reload requested...")
    new = load_config(CONFIG_FILE)
    config.update(new)
    logger.info("Config updated dynamically.")
    if config["ha_discovery"]:
        publish_discovery(client)


# ------------------ Graceful Shutdown ------------------
def handle_signal(sig, frame):
    global running
    logger.info("Received shutdown signal.")
    running = False

signal.signal(signal.SIGINT, handle_signal)
signal.signal(signal.SIGTERM, handle_signal)


# ------------------ Main ------------------
def main():
    client = mqtt.Client(client_id=config["mqtt_client_id"])
    lwt_topic = "sensehat/status"
    client.will_set(lwt_topic, payload=json.dumps({"status": "offline"}), qos=1, retain=True)

    if config["mqtt_username"]:
        client.username_pw_set(config["mqtt_username"], config["mqtt_password"])

    light_ctrl = LightController(client)

    # --- MQTT Callbacks ---
    def on_connect(c, userdata, flags, rc):
        logger.info(f"MQTT connected rc={rc}")
        c.publish(lwt_topic, json.dumps({"status": "online"}), qos=1, retain=True)
        if config["enable_ota_reload"]:
            c.subscribe(config["ota_reload_topic"])
            logger.info(f"Subscribed to OTA topic: {config['ota_reload_topic']}")
        if config["enable_light"]:
            c.subscribe(f"{config['light_topic']}/set")
            logger.info(f"Subscribed to Light topic: {config['light_topic']}/set")

    def on_message(c, userdata, msg):
        logger.info(f"Message Received: {msg.topic}")
        payload = {}
        try:
            payload = json.loads(msg.payload.decode())
        except:
            logger.error(f"Bad JSON payload: {msg.payload}")
            return

        # OTA reload
        if config["enable_ota_reload"] and msg.topic == config["ota_reload_topic"]:
            if msg.payload.decode().strip().lower() == "reload":
                reload_config(c)
                return

        # Light handling
        if config["enable_light"] and msg.topic == f"{config['light_topic']}/set":
            light_ctrl.handle_payload(payload)

    client.on_connect = on_connect
    client.on_message = on_message

    logger.info(f"Connecting to MQTT broker {config['mqtt_host']}:{config['mqtt_port']}")
    client.connect(config["mqtt_host"],config["mqtt_port"],60)
    client.loop_start()
    publish_discovery(client)

    # Keep the LED effect responsive without changing the sensor publish
    # interval. Effects are advanced in this same process every 50 ms.
    next_publish = 0.0

    while running:
        now = time.monotonic()

        # Publish sensor readings on their normal schedule.
        if now >= next_publish:
            publish_readings(client)
            sleep_sec = config["publish_interval"] + random.uniform(
                0, config["jitter_max"]
            )
            next_publish = now + sleep_sec

        # Advance flash/blink independently of sensor publishing.
        light_ctrl.update_effect()

        time.sleep(0.05)

    client.loop_stop()
    client.disconnect()
    logger.info("Service stopped cleanly.")


if __name__ == "__main__":
    main()
