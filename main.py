"""
SIM A7670E — MQTT Integration (Upgraded)
Two-way communication with MQTT Explorer (or any MQTT client)

Topics (subscribe in MQTT Explorer):
  sim/status         — module status updates
  sim/sms/inbox      — incoming SMS payloads (JSON)
  sim/sms/sent       — outgoing SMS confirmations
  sim/alert          — alert events
  sim/signal         — periodic signal strength updates
  sim/log            — debug/info logs

Topics (publish FROM MQTT Explorer to control the device):
  sim/command        — send a command (see COMMAND_MAP below)

Supported commands via MQTT Explorer publish to sim/command:
  STATUS             — publish current module status + signal strength
  ALERT ON           — trigger beep alert
  ALERT OFF          — stop alert
  SEND SMS:<number>:<message>  — send SMS e.g. SEND SMS:+639171234567:Hello
  SIGNAL             — publish current signal strength
  REBOOT             — close and reopen serial connection
"""

import serial
import serial.tools.list_ports
import time
import json
import threading
import winsound
import logging
import uuid
import paho.mqtt.client as mqtt

# ─────────────────────────────────────────────
# CONFIG — edit these to match your setup
# ─────────────────────────────────────────────
SERIAL_PORT   = "COM17"       # AT port from Device Manager
BAUD_RATE     = 115200
MQTT_BROKER   = "localhost"            # local Mosquitto broker
MQTT_PORT     = 1883
MQTT_CLIENT_ID = f"SIM_A7670E_{uuid.uuid4().hex[:8]}"  # unique ID every run

# MQTT Topics
TOPIC_STATUS   = "sim/status"
TOPIC_INBOX    = "sim/sms/inbox"
TOPIC_SENT     = "sim/sms/sent"
TOPIC_ALERT    = "sim/alert"
TOPIC_SIGNAL   = "sim/signal"
TOPIC_LOG      = "sim/log"
TOPIC_COMMAND  = "sim/command"   # subscribe to this for inbound commands

SIGNAL_INTERVAL = 60   # seconds between auto signal strength publishes
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger("SIM_A7670E")

ser = None
mqtt_client = None
alert_active = False
serial_lock = threading.Lock()


# ══════════════════════════════════════════════
# SERIAL HELPERS
# ══════════════════════════════════════════════

def open_serial(port=SERIAL_PORT, baud=BAUD_RATE, retries=5, delay=3):
    """Open serial port with retry logic."""
    global ser
    for attempt in range(1, retries + 1):
        try:
            ser = serial.Serial(port, baud, timeout=1)
            time.sleep(2)
            log.info(f"Serial opened on {port} (attempt {attempt})")
            return True
        except serial.SerialException as e:
            log.warning(f"Serial open failed (attempt {attempt}/{retries}): {e}")
            time.sleep(delay)
    log.error("Could not open serial port after all retries.")
    return False


def send_at(cmd, wait=1):
    """Send an AT command and return the response."""
    global ser
    if not ser or not ser.is_open:
        log.error("Serial port is not open.")
        return ""
    with serial_lock:
        try:
            ser.write((cmd + "\r\n").encode())
            time.sleep(wait)
            response = ser.read(ser.in_waiting).decode(errors="ignore")
            log.debug(f">>> {cmd}\n{response.strip()}")
            return response
        except serial.SerialException as e:
            log.error(f"Serial error on send_at({cmd}): {e}")
            return ""


def reboot_serial():
    """Close and reopen the serial port."""
    global ser
    log.info("Rebooting serial connection...")
    try:
        if ser and ser.is_open:
            ser.close()
    except Exception:
        pass
    time.sleep(2)
    success = open_serial()
    if success:
        init_module()
        mqtt_publish(TOPIC_STATUS, {"event": "reboot", "status": "reconnected"})
    else:
        mqtt_publish(TOPIC_STATUS, {"event": "reboot", "status": "failed"})


def init_module():
    """Initialize the module after connecting."""
    log.info("Initializing SIM A7670E...")
    send_at("AT")
    send_at("AT+CMGF=1")           # SMS text mode
    send_at("AT+CNMI=2,2,0,0,0")  # push incoming SMS as URC
    send_at("AT+CMGD=1,4")        # clear stored SMS to free memory
    log.info("Module initialized.")


def get_signal():
    """Return signal strength as an integer (0–31), or -1 on error."""
    response = send_at("AT+CSQ")
    try:
        # Response looks like: +CSQ: 18,0
        part = response.split("+CSQ:")[1].split(",")[0].strip()
        return int(part)
    except (IndexError, ValueError):
        return -1


def get_status():
    """Return a status dict with signal, SIM, and network info."""
    csq  = send_at("AT+CSQ").strip()
    cpin = send_at("AT+CPIN?").strip()
    creg = send_at("AT+CREG?").strip()
    cops = send_at("AT+COPS?").strip()
    return {
        "signal_raw": csq,
        "sim":        cpin,
        "network":    creg,
        "operator":   cops,
    }


# ══════════════════════════════════════════════
# SMS
# ══════════════════════════════════════════════

def send_sms(number, text):
    """Send an SMS and publish confirmation to MQTT."""
    if not number.startswith("+"):
        number = "+" + number
    log.info(f"Sending SMS to {number}: {text}")
    with serial_lock:
        try:
            ser.write((f'AT+CMGS="{number}"\r\n').encode())
            time.sleep(0.5)
            ser.write((text + "\x1a").encode())
            time.sleep(4)
            response = ser.read(ser.in_waiting).decode(errors="ignore")
            success = "+CMGS:" in response
            mqtt_publish(TOPIC_SENT, {
                "to": number,
                "text": text,
                "success": success,
                "response": response.strip()
            })
            log.info(f"SMS {'sent' if success else 'FAILED'} to {number}")
            return success
        except serial.SerialException as e:
            log.error(f"SMS send error: {e}")
            return False


# ══════════════════════════════════════════════
# ALERTS
# ══════════════════════════════════════════════

def trigger_alert(sender=None):
    """Trigger a beep alert and publish to MQTT."""
    global alert_active
    alert_active = True
    log.info("Alert triggered!")
    mqtt_publish(TOPIC_ALERT, {"event": "ALERT ON", "triggered_by": sender or "MQTT"})
    winsound.Beep(1000, 1500)


def stop_alert(sender=None):
    """Stop alert state and publish to MQTT."""
    global alert_active
    alert_active = False
    log.info("Alert stopped.")
    mqtt_publish(TOPIC_ALERT, {"event": "ALERT OFF", "triggered_by": sender or "MQTT"})


# ══════════════════════════════════════════════
# MQTT HELPERS
# ══════════════════════════════════════════════

def mqtt_publish(topic, payload):
    """Publish a dict payload as JSON to a topic."""
    global mqtt_client
    if mqtt_client and mqtt_client.is_connected():
        try:
            mqtt_client.publish(topic, json.dumps(payload), qos=1)
            log.debug(f"Published to {topic}: {payload}")
        except Exception as e:
            log.error(f"MQTT publish error: {e}")
    else:
        log.warning(f"MQTT not connected — skipped publish to {topic}")


# ══════════════════════════════════════════════
# COMMAND HANDLER (SMS + MQTT Explorer)
# ══════════════════════════════════════════════

def handle_command(cmd, source="unknown"):
    """
    Process a command string from SMS or MQTT Explorer.
    source = phone number (for SMS) or "MQTT" (for MQTT Explorer)
    """
    cmd = cmd.strip().upper()
    log.info(f"Command from {source}: {cmd}")

    if cmd == "STATUS":
        status = get_status()
        status["source"] = source
        mqtt_publish(TOPIC_STATUS, status)
        if source != "MQTT":
            send_sms(source, "PC is online and listening!")

    elif cmd == "ALERT ON":
        trigger_alert(sender=source)
        if source != "MQTT":
            send_sms(source, "Alert activated!")

    elif cmd == "ALERT OFF":
        stop_alert(sender=source)
        if source != "MQTT":
            send_sms(source, "Alert deactivated.")

    elif cmd == "SIGNAL":
        rssi = get_signal()
        mqtt_publish(TOPIC_SIGNAL, {"rssi": rssi, "source": source})
        if source != "MQTT":
            send_sms(source, f"Signal: {rssi}/31")

    elif cmd == "REBOOT":
        mqtt_publish(TOPIC_LOG, {"info": "Reboot command received", "source": source})
        threading.Thread(target=reboot_serial, daemon=True).start()

    elif cmd.startswith("SEND SMS:"):
        # Format: SEND SMS:+639171234567:Your message here
        try:
            _, rest = cmd.split("SEND SMS:", 1)
            number, text = rest.split(":", 1)
            send_sms(number.strip(), text.strip())
        except ValueError:
            mqtt_publish(TOPIC_LOG, {"error": "Invalid SEND SMS format. Use: SEND SMS:<number>:<message>"})

    else:
        mqtt_publish(TOPIC_LOG, {"warning": f"Unknown command: {cmd}", "source": source})
        if source != "MQTT":
            send_sms(source, f"Unknown command: {cmd}")


# ══════════════════════════════════════════════
# MQTT CALLBACKS
# ══════════════════════════════════════════════

def on_connect(client, userdata, flags, rc):
    if rc == 0:
        log.info(f"Connected to MQTT broker: {MQTT_BROKER}:{MQTT_PORT}")
        client.subscribe(TOPIC_COMMAND, qos=1)
        log.info(f"Subscribed to: {TOPIC_COMMAND}")
        mqtt_publish(TOPIC_STATUS, {"event": "startup", "status": "online", "module": "SIM A7670E"})
    else:
        log.error(f"MQTT connection failed, rc={rc}")


def on_disconnect(client, userdata, rc):
    if rc != 0:
        log.warning(f"Unexpected MQTT disconnect (rc={rc}). Will auto-reconnect...")


def on_message(client, userdata, msg):
    """Handle commands published to sim/command from MQTT Explorer."""
    payload = msg.payload.decode(errors="ignore").strip()
    log.info(f"MQTT command received on {msg.topic}: {payload}")
    handle_command(payload, source="MQTT")


def setup_mqtt():
    """Create and connect the MQTT client with reconnect logic."""
    global mqtt_client
    client = mqtt.Client(client_id=MQTT_CLIENT_ID, clean_session=True)
    client.on_connect    = on_connect
    client.on_disconnect = on_disconnect
    client.on_message    = on_message
    client.reconnect_delay_set(min_delay=2, max_delay=30)

    try:
        client.connect(MQTT_BROKER, MQTT_PORT, keepalive=60)
    except Exception as e:
        log.error(f"Initial MQTT connect failed: {e}")

    client.loop_start()   # runs in background thread
    mqtt_client = client
    return client


# ══════════════════════════════════════════════
# SIGNAL MONITOR (background thread)
# ══════════════════════════════════════════════

def signal_monitor():
    """Periodically publish signal strength to MQTT Explorer."""
    while True:
        time.sleep(SIGNAL_INTERVAL)
        rssi = get_signal()
        mqtt_publish(TOPIC_SIGNAL, {"rssi": rssi, "unit": "0-31"})
        log.info(f"Signal: {rssi}/31")


# ══════════════════════════════════════════════
# SMS LISTENER (main loop)
# ══════════════════════════════════════════════

def sms_listener():
    """
    Main loop: reads the serial port for incoming SMS URCs (+CMT)
    and dispatches commands.
    """
    log.info("Listening for SMS commands...")
    while True:
        try:
            if ser and ser.is_open and ser.in_waiting:
                with serial_lock:
                    data = ser.read(ser.in_waiting).decode(errors="ignore")

                if "+CMT:" in data:
                    lines = data.strip().split("\n")
                    for i, line in enumerate(lines):
                        if "+CMT:" in line:
                            parts = line.split(",")
                            sender = parts[0].replace('+CMT: "', '').replace('"', '').strip()
                            if i + 1 < len(lines):
                                msg_text = lines[i + 1].strip()

                                # Publish raw SMS to MQTT Explorer
                                mqtt_publish(TOPIC_INBOX, {
                                    "from": sender,
                                    "text": msg_text,
                                })

                                # Process as command
                                handle_command(msg_text, source=sender)

            time.sleep(0.2)

        except serial.SerialException as e:
            log.error(f"Serial read error: {e}. Attempting reconnect in 5s...")
            mqtt_publish(TOPIC_STATUS, {"event": "serial_error", "error": str(e)})
            time.sleep(5)
            reboot_serial()

        except Exception as e:
            log.error(f"Unexpected error in SMS listener: {e}")
            time.sleep(1)


# ══════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════

if __name__ == "__main__":
    log.info("=== SIM A7670E MQTT Bridge Starting ===")

    # 1. Open serial
    if not open_serial():
        log.critical("Failed to open serial port. Exiting.")
        exit(1)

    # 2. Initialize module
    init_module()

    # 3. Connect to MQTT broker
    setup_mqtt()
    time.sleep(2)  # give MQTT time to connect

    # 4. Start signal monitor in background
    threading.Thread(target=signal_monitor, daemon=True).start()

    # 5. Start SMS listener (blocks forever)
    try:
        sms_listener()
    except KeyboardInterrupt:
        log.info("Shutting down...")
        mqtt_publish(TOPIC_STATUS, {"event": "shutdown", "status": "offline"})
        time.sleep(1)
        if mqtt_client:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()
        if ser and ser.is_open:
            ser.close()
        log.info("Goodbye.")