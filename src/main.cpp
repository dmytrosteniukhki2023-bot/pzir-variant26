#include <Arduino.h>
#include <OneWire.h>
#include <DallasTemperature.h>

static const int PIN_ONEWIRE = 4;   // DS18B20 data (pull-up 4.7k to 3V3)
static const int PIN_FLOW_BTN = 18; // Flow pulse simulation (active LOW to GND)
static const int PIN_ALARM_LED = 2; // Alarm indicator LED

static const char* DEVICE_ID = "cool-26";
static const char* SOURCE_NAME = "simulated";

static const float TEMP_HIGH_THRESHOLD = 60.0f;
static const float TEMP_CLEAR_THRESHOLD = 55.0f;
static const float FLOW_ABSENT_THRESHOLD = 0.1f;
static const unsigned long HOLD_MS = 10000UL;
static const unsigned long TELEMETRY_PERIOD_MS = 2000UL;

OneWire oneWire(PIN_ONEWIRE);
DallasTemperature sensors(&oneWire);

volatile unsigned long flowPulseCount = 0;
unsigned long lastPulseDebounceMs = 0;

unsigned long lastTelemetryMs = 0;
unsigned long hazardStartMs = 0;
bool hazardTimingActive = false;
bool alarmActive = false;
String activeCommandId = "";
unsigned long eventSeq = 0;

void IRAM_ATTR onFlowPulseISR() {
  flowPulseCount++;
}

String makeIsoUtcApprox(unsigned long elapsedSec) {
  // Для автономної симуляції Wokwi без RTC/NTP: базовий UTC-якорь + зміщення
  unsigned long totalSec = elapsedSec;
  unsigned long hh = (totalSec / 3600UL) % 24UL;
  unsigned long mm = (totalSec / 60UL) % 60UL;
  unsigned long ss = totalSec % 60UL;
  char buf[32];
  snprintf(buf, sizeof(buf), "2026-12-18T%02lu:%02lu:%02luZ", hh, mm, ss);
  return String(buf);
}

float readFlowLmin(unsigned long windowMs) {
  noInterrupts();
  unsigned long pulses = flowPulseCount;
  flowPulseCount = 0;
  interrupts();

  // Узгоджена модель імпульсів для демонстрації (0.0 L/min при відсутності імпульсів)
  if (pulses == 0) {
    return 0.0f;
  }
  float pulsesPerSec = (float)pulses / ((float)windowMs / 1000.0f);
  return pulsesPerSec * 1.25f;
}

void emitTelemetry(float tempC, float flowLmin, const String& isoTime) {
  eventSeq++;
  Serial.print("{\"schema_version\":1,\"event_id\":\"wokwi-evt-");
  Serial.print(eventSeq);
  Serial.print("\",\"device_id\":\"");
  Serial.print(DEVICE_ID);
  Serial.print("\",\"observed_at\":\"");
  Serial.print(isoTime);
  Serial.print("\",\"source\":\"");
  Serial.print(SOURCE_NAME);
  Serial.print("\",\"metrics\":{\"temperature_c\":{\"value\":");
  Serial.print(tempC, 2);
  Serial.print(",\"unit\":\"C\"},\"flow_lmin\":{\"value\":");
  Serial.print(flowLmin, 2);
  Serial.print(",\"unit\":\"L/min\"}}}");
  Serial.println();
}

void emitAck(const String& cmdId, const String& status, const String& isoTime) {
  Serial.print("{\"schema_version\":1,\"command_id\":\"");
  Serial.print(cmdId);
  Serial.print("\",\"device_id\":\"");
  Serial.print(DEVICE_ID);
  Serial.print("\",\"status\":\"");
  Serial.print(status);
  Serial.print("\",\"ack_at\":\"");
  Serial.print(isoTime);
  Serial.println("\"}");
}

void handleSerialCommand(const String& line) {
  // Очікуємо просту команду від шлюзу/оператора, напр.: CMD:alarm_on:cmd-123 або CMD:alarm_off:cmd-124
  if (!line.startsWith("CMD:")) {
    return;
  }
  int firstColon = line.indexOf(':', 4);
  if (firstColon == -1) {
    return;
  }
  String action = line.substring(4, firstColon);
  String cmdId = line.substring(firstColon + 1);
  cmdId.trim();

  unsigned long nowSec = millis() / 1000UL;
  String isoNow = makeIsoUtcApprox(nowSec);

  if (action == "alarm_on") {
    alarmActive = true;
    activeCommandId = cmdId;
    digitalWrite(PIN_ALARM_LED, HIGH);
    emitAck(cmdId, "applied", isoNow);
  } else if (action == "alarm_off") {
    alarmActive = false;
    activeCommandId = "";
    digitalWrite(PIN_ALARM_LED, LOW);
    emitAck(cmdId, "applied", isoNow);
  }
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_FLOW_BTN, INPUT_PULLUP);
  pinMode(PIN_ALARM_LED, OUTPUT);
  digitalWrite(PIN_ALARM_LED, LOW);

  attachInterrupt(digitalPinToInterrupt(PIN_FLOW_BTN), onFlowPulseISR, FALLING);

  sensors.begin();
  Serial.println("# Wokwi Variant 26 v2 ready (GPIO4=DS18B20, GPIO18=flow, GPIO2=LED)");
}

void loop() {
  while (Serial.available() > 0) {
    String incoming = Serial.readStringUntil('\n');
    incoming.trim();
    if (incoming.length() > 0) {
      handleSerialCommand(incoming);
    }
  }

  unsigned long nowMs = millis();
  if (nowMs - lastTelemetryMs < TELEMETRY_PERIOD_MS) {
    return;
  }
  unsigned long elapsedWindow = nowMs - lastTelemetryMs;
  lastTelemetryMs = nowMs;

  sensors.requestTemperatures();
  float tempC = sensors.getTempCByIndex(0);
  if (tempC < -55.0f || tempC > 150.0f) {
    tempC = 25.0f;
  }

  float flowLmin = readFlowLmin(elapsedWindow);
  String isoTime = makeIsoUtcApprox(nowMs / 1000UL);

  emitTelemetry(tempC, flowLmin, isoTime);

  bool hazardCond = (tempC > TEMP_HIGH_THRESHOLD) && (flowLmin <= FLOW_ABSENT_THRESHOLD);
  if (hazardCond) {
    if (!hazardTimingActive) {
      hazardTimingActive = true;
      hazardStartMs = nowMs;
    } else if (!alarmActive && (nowMs - hazardStartMs >= HOLD_MS)) {
      activeCommandId = "cmd-local-" + String(eventSeq);
      digitalWrite(PIN_ALARM_LED, HIGH);
      alarmActive = true;
      emitAck(activeCommandId, "applied", isoTime);
    }
  } else {
    hazardTimingActive = false;
    if (alarmActive && tempC <= TEMP_CLEAR_THRESHOLD && flowLmin > FLOW_ABSENT_THRESHOLD) {
      String clearCmdId = "cmd-clear-" + String(eventSeq);
      digitalWrite(PIN_ALARM_LED, LOW);
      alarmActive = false;
      emitAck(clearCmdId, "applied", isoTime);
    }
  }
}