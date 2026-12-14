# Сателлит Джарвиса

Копия рабочего сателлита «Jarvis Salon»: Linux Voice Assistant (LVA) с правками Джарвиса.

Что внутри:
- `jarvis-lva.patch`: сигнал окончания после каждого ответа (с паузой 1,5 с, чтобы не обрезать хвост) и звук перед продолжением диалога;
- `wakewords/`: свои модели «Джарвис» (1 и 2) для openWakeWord;
- `sounds/`: короткий сигнал и голосовые отклики «Слушаю»;
- `jarvis-sounds.py`: подменяет звук пробуждения голосовым откликом из приложения Джарвис;
- `jarvis-volume.py`: колесо громкости колонки Lenovo Go.

## Установка нового сателлита

На чистом Raspberry Pi OS (Debian 13), под пользователем сателлита:

```
git clone https://github.com/Dinitroll/jarvis-checks.git
cd jarvis-checks/satellite
./install.sh "Jarvis Kitchen" http://<IP Home Assistant>
```

Потом в Home Assistant:
1. «Настройки» → «Устройства» → ESPHome находит новое устройство, добавить.
2. В устройстве: Assistant = «Джарвис», Wake word 2 = «Джарвис 2 (OWW)», чувствительность 0.5.
3. Колонку выбрать в приложении Джарвис («Настройки» → «Голос»).

LVA закреплён на проверенном коммите. Обновлять LVA (`git pull`) только с проверкой, что патч ещё применяется.

## Двойная проверка «Джарвиса» (против ложных срабатываний)
`jarvis-verify-patch.py` дописывает в `linux_voice_assistant/wake_word/detection.py` вторую модель-проверку:
«Джарвис 2» срабатывает, только если модель «Джарвис» (1) тоже услышала слово в пределах 1,5 с.
Настройки — `verify.conf` (drop-in systemd). Каждое срабатывание пишется в журнал как `jarvis.wake: ACCEPT/REJECT/HIT` с оценками обеих моделей:
`journalctl -u linux-voice-assistant | grep jarvis.wake`.

## Кнопки Lenovo Go
`jarvis-buttons.py` (служба `jarvis-buttons.service`, от root — читает /dev/hidraw) ловит «Поднять трубку» и Teams:
нажать / два раза / подержать. Карта действий — `~/.jarvis-buttons.json`, её пишет приложение «Джарвис»
(Голос → колонка → Кнопки). Кнопка «Положить трубку» сигнала не шлёт, пока нет звонка.
