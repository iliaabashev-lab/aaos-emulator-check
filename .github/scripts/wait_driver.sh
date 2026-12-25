#!/usr/bin/env bash
# После последней перезагрузки автопилота Android ещё грузится, хотя adb уже отвечает.
# Ждёт загрузку, профиль водителя на экране и его разблокировку. Нужны ADB, ADB_PORT, SERIAL, DRIVER.
D() { timeout 60 "$ADB" -P "$ADB_PORT" -s "$SERIAL" shell "$@" 2>/dev/null | tr -d '\r'; }
timeout 300 "$ADB" -P "$ADB_PORT" -s "$SERIAL" wait-for-device
for _ in $(seq 1 120); do [ "$(D getprop sys.boot_completed)" = 1 ] && break; sleep 2; done
for _ in $(seq 1 45); do [ "$(D am get-current-user)" = "$DRIVER" ] && break; sleep 2; done
if [ "$(D am get-current-user)" != "$DRIVER" ]; then
  echo "на экране не водитель: переключаю, как это сделал бы он сам"
  D am switch-user "$DRIVER"
fi
for _ in $(seq 1 60); do
  D dumpsys user | grep -A3 "UserInfo{$DRIVER:" | grep -q RUNNING_UNLOCKED && break
  sleep 2
done
sleep 20
echo "Android загружен, на экране пользователь $(D am get-current-user), водитель $DRIVER"
