# Варіант 26: система водяного охолодження

Проєкт контролює температуру води DS18B20 та потік YF-S201. Аварія вмикається, якщо температура перевищує 60 °C і потік не перевищує 0,1 л/хв протягом 10 секунд. Вимкнення відбувається після охолодження до 55 °C або нижче та відновлення потоку.

## прошивка

PlatformIO збирає `src/main.cpp`. `platformio.ini` фіксує ESP32 Arduino platform та версії OneWire/DallasTemperature. `diagram.json` задає DS18B20 на GPIO4, кнопку потоку на GPIO18 і LED аварії на GPIO2.

## Запуск із живою симуляцією Wokwi

1. Створіть середовище Python і встановіть залежності: `python -m pip install -r requirements.txt`.
2. Якщо `.env` ще немає, створіть його з шаблону: `Copy-Item config.example.env .env` (PowerShell) або `cp config.example.env .env`. Збережіть наявний `.env` із локальними ключами.
3. Зберіть прошивку: `pio run`.
4. Запустіть проєкт у Wokwi for VS Code. `wokwi.toml` вмикає локальний RFC2217 сервер на порту 4000. Залиште вкладку симуляції відкритою, щоб вона продовжувала виконання.
5. В окремому терміналі запустіть API: `python -m uvicorn server_app:app --reload --port 8000`.
6. Запустіть міст: `python bt_gateway.py --port rfc2217://127.0.0.1:4000`. Він читає живі рядки UART із Wokwi, передає їх у FastAPI та публікує їх в Adafruit IO, якщо `AIO_ENABLED=true` і налаштовані ключі. У `.env` можна вибрати цей порт за замовчуванням через `TRANSPORT_MODE=wokwi`.

Для фізичного Bluetooth/USB UART задайте `TRANSPORT_MODE=bt_spp` і `BT_PORT=COM5` (або відповідний порт). Шлюз ставить поточний UTC час комп'ютера на кадри симуляції, оскільки в ESP32 симуляції немає RTC.

## Перевірка

- Python: `python -m pytest -v test_variant26_policy.py`
- Прошивка: `pio run`

`.env`, SQLite файли та зібрані артефакти ігноруються Git. Сервер і шлюз використовують `SQLITE_PATH` з `.env`; типовий файл — `cooling_variant26.db`.
