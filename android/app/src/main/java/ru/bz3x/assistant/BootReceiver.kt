package ru.bz3x.assistant

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

/**
 * Автозапуск после включения магнитолы и после обновления приложения. Android 11 даёт микрофон службе, только
 * если её запустил видимый экран, поэтому сначала на секунду открывается экран Той (это разрешено приложению
 * с правом «поверх окон»), он и запускает службу.
 *
 * Приёмник directBootAware: LOCKED_BOOT_COMPLETED приходит раньше BOOT_COMPLETED, и если водитель уже
 * разблокирован (на магнитоле обычно без пароля), Той стартует раньше. Пока хранилище закрыто, экран и служба
 * недоступны: приёмник только пишет об этом в logcat и ждёт BOOT_COMPLETED.
 */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val action = intent.action ?: ""
        if (!Toy.ready(ctx)) {
            Log.i("Toy", "boot: $action до разблокировки водителя, жду BOOT_COMPLETED")
            return
        }
        if (!Prefs.enabled) {
            Journal.w("boot", "$action: Той выключен водителем, не запускаю")
            return
        }
        if (VoiceService.self != null && action != Intent.ACTION_MY_PACKAGE_REPLACED) {
            Journal.w("boot", "$action: служба уже работает")
            return
        }
        Journal.w("boot", action)
        try {
            ctx.startActivity(Intent(ctx, MainActivity::class.java).putExtra("quiet", true).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_NO_ANIMATION))
        } catch (t: Throwable) {
            Journal.w("boot", "экран не открылся: $t")
            VoiceService.start(ctx)
        }
    }
}
