#include <Arduino.h>
#include <DallasTemperature.h>
#include <OneWire.h>
#include <esp_system.h>
#include <math.h>
#include <stdint.h>

static const uint8_t PIN_ONEWIRE = 4;   // DS18B20 DQ, з підтяжкою 4.7 кОм до 3V3
static const uint8_t PIN_FLOW_BTN = 18; // Імпульси потоку, кнопка замикає GPIO на GND
static const uint8_t PIN_ALARM_LED = 2;
static const uint32_t TELEMETRY_PERIOD_MS = 2000UL;
static const uint32_t DS_DIAGNOSTIC_PERIOD_MS = 5000UL;

static const char *DEVICE_ID = "cool-26";
static const char *SOURCE_NAME = "simulated";

OneWire oneWire(PIN_ONEWIRE);
DallasTemperature sensors(&oneWire);

volatile uint32_t flowPulseCount = 0;
DeviceAddress ds18b20Address;
bool ds18b20Found = false;
bool alarmActive = false;
uint32_t bootNonce = 0;
uint32_t eventSeq = 0;
uint32_t lastTelemetryMs = 0;
uint32_t lastDsDiagnosticMs = 0;

void IRAM_ATTR onFlowPulseISR() {
  const uint32_t currentCount = flowPulseCount;
  flowPulseCount = currentCount + 1U;
}

void printRomAddress(const uint8_t *address) {
  for (uint8_t i = 0; i < 8; ++i) {
    if (address[i] < 0x10) {
      Serial.print('0');
    }
    Serial.print(address[i], HEX);
    if (i != 7) {
      Serial.print(' ');
    }
  }
}

void diagnoseOneWireBus() {
  const int idleLevel = digitalRead(PIN_ONEWIRE);
  const bool presencePulse = oneWire.reset();
  Serial.printf("# 1-Wire GPIO%u idle=%s reset=%s\n",
                static_cast<unsigned>(PIN_ONEWIRE),
                idleLevel == HIGH ? "HIGH" : "LOW",
                presencePulse ? "presence" : "no-presence");

  ds18b20Found = false;
  uint8_t validDs18b20Count = 0;
  uint8_t address[8];
  oneWire.reset_search();
  while (oneWire.search(address)) {
    const bool crcOk = OneWire::crc8(address, 7) == address[7];
    Serial.print("# 1-Wire ROM=");
    printRomAddress(address);
    Serial.printf(" crc=%s family=0x%02X\n", crcOk ? "ok" : "bad", address[0]);

    if (crcOk && address[0] == 0x28) {
      if (!ds18b20Found) {
        memcpy(ds18b20Address, address, sizeof(ds18b20Address));
      }
      ds18b20Found = true;
      ++validDs18b20Count;
    }
  }
  oneWire.reset_search();

  Serial.printf("# DS18B20 devices=%u valid_roms=%u\n",
                static_cast<unsigned>(sensors.getDeviceCount()),
                static_cast<unsigned>(validDs18b20Count));
  if (ds18b20Found) {
    Serial.print("# DS18B20 selected ROM=");
    printRomAddress(ds18b20Address);
    Serial.println();
  }
}

bool readTemperatureC(float &temperatureC) {
  if (!ds18b20Found) {
    return false;
  }

  sensors.requestTemperaturesByAddress(ds18b20Address);
  const float rawTemperatureC = sensors.getTempC(ds18b20Address);
  if (rawTemperatureC == DEVICE_DISCONNECTED_C || isnan(rawTemperatureC) ||
      isinf(rawTemperatureC) || rawTemperatureC < -55.0f || rawTemperatureC > 125.0f) {
    Serial.print("# WARN: DS18B20 invalid raw=");
    Serial.println(rawTemperatureC, 2);
    return false;
  }

  temperatureC = rawTemperatureC;
  return true;
}

float readFlowLmin(uint32_t windowMs) {
  noInterrupts();
  const uint32_t pulses = flowPulseCount;
  flowPulseCount = 0;
  interrupts();

  if (pulses == 0 || windowMs == 0) {
    return 0.0f;
  }
  const float pulsesPerSecond = static_cast<float>(pulses) /
                                (static_cast<float>(windowMs) / 1000.0f);
  return pulsesPerSecond * 1.25f;
}

void emitTelemetry(float temperatureC, float flowLmin, uint32_t uptimeMs) {
  ++eventSeq;
  Serial.print("{\"schema_version\":1,\"event_id\":\"wokwi-");
  Serial.print(bootNonce, HEX);
  Serial.print('-');
  Serial.print(eventSeq);
  Serial.print("\",\"device_id\":\"");
  Serial.print(DEVICE_ID);
  Serial.print("\",\"source\":\"");
  Serial.print(SOURCE_NAME);
  Serial.print("\",\"uptime_ms\":");
  Serial.print(uptimeMs);
  Serial.print(",\"metrics\":{\"temperature_c\":{\"value\":");
  Serial.print(temperatureC, 2);
  Serial.print(",\"unit\":\"C\"},\"flow_lmin\":{\"value\":");
  Serial.print(flowLmin, 2);
  Serial.println(",\"unit\":\"L/min\"}}}");
}

void emitAck(const String &commandId, const char *status) {
  Serial.print("{\"type\":\"ack\",\"schema_version\":1,\"command_id\":\"");
  Serial.print(commandId);
  Serial.print("\",\"device_id\":\"");
  Serial.print(DEVICE_ID);
  Serial.print("\",\"status\":\"");
  Serial.print(status);
  Serial.println("\"}");
}

String extractJsonStringField(const String &json, const String &key) {
  const String pattern = "\"" + key + "\"";
  const int keyPos = json.indexOf(pattern);
  if (keyPos < 0) {
    return "";
  }
  const int colonPos = json.indexOf(':', keyPos + pattern.length());
  if (colonPos < 0) {
    return "";
  }
  const int firstQuote = json.indexOf('"', colonPos + 1);
  if (firstQuote < 0) {
    return "";
  }
  const int secondQuote = json.indexOf('"', firstQuote + 1);
  if (secondQuote < 0) {
    return "";
  }
  return json.substring(firstQuote + 1, secondQuote);
}

void applyCommand(const String &action, const String &commandId) {
  if (commandId.isEmpty()) {
    return;
  }

  if (action == "alarm_on") {
    alarmActive = true;
    digitalWrite(PIN_ALARM_LED, HIGH);
    emitAck(commandId, "applied");
  } else if (action == "alarm_off") {
    alarmActive = false;
    digitalWrite(PIN_ALARM_LED, LOW);
    emitAck(commandId, "applied");
  } else {
    emitAck(commandId, "rejected");
  }
}

void handleSerialCommand(const String &line) {
  if (!line.startsWith("{")) {
    return;
  }

  const String messageType = extractJsonStringField(line, "type");
  const String commandId = extractJsonStringField(line, "command_id");
  const String action = extractJsonStringField(line, "action");
  if (messageType == "command" && commandId.length() > 0 && action.length() > 0) {
    applyCommand(action, commandId);
  }
}

void setup() {
  Serial.begin(115200);
  Serial.setTimeout(50);
  Serial.println("# FIRMWARE_DIAG=variant26-ds18b20-gpio4-v1");
  pinMode(PIN_FLOW_BTN, INPUT_PULLUP);
  pinMode(PIN_ONEWIRE, INPUT_PULLUP);
  pinMode(PIN_ALARM_LED, OUTPUT);
  digitalWrite(PIN_ALARM_LED, LOW);
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW_BTN), onFlowPulseISR, FALLING);

  bootNonce = esp_random();
  sensors.begin();
  sensors.setWaitForConversion(true);
  sensors.setResolution(12);
  diagnoseOneWireBus();
  lastDsDiagnosticMs = millis();
  Serial.println("# Variant 26 ready (GPIO4=DS18B20, GPIO18=flow, GPIO2=alarm)");
}

void loop() {
  while (Serial.available() > 0) {
    String incoming = Serial.readStringUntil('\n');
    incoming.trim();
    if (!incoming.isEmpty()) {
      handleSerialCommand(incoming);
    }
  }

  const uint32_t nowMs = millis();
  if (nowMs - lastTelemetryMs < TELEMETRY_PERIOD_MS) {
    if (!ds18b20Found && nowMs - lastDsDiagnosticMs >= DS_DIAGNOSTIC_PERIOD_MS) {
      diagnoseOneWireBus();
      lastDsDiagnosticMs = nowMs;
    }
    return;
  }

  const uint32_t elapsedWindowMs = nowMs - lastTelemetryMs;
  lastTelemetryMs = nowMs;

  float temperatureC = 0.0f;
  const float flowLmin = readFlowLmin(elapsedWindowMs);
  if (!readTemperatureC(temperatureC)) {
    if (nowMs - lastDsDiagnosticMs >= DS_DIAGNOSTIC_PERIOD_MS) {
      diagnoseOneWireBus();
      lastDsDiagnosticMs = nowMs;
    }
    return;
  }

  emitTelemetry(temperatureC, flowLmin, nowMs);
}
