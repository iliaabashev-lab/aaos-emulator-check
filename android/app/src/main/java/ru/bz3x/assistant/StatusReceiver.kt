package ru.bz3x.assistant

import android.Manifest
import android.app.Activity
import android.content.BroadcastReceiver
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.provider.Settings

/** SHA-256 ключа облака в шестнадцатеричном виде: по нему студия узнаёт ключ, не видя его самого. */
fun tokenSha256(token: String): String =
    java.security.MessageDigest.getInstance("SHA-256").digest(token.toByteArray()).joinToString("") { "%02x".format(it) }

/**
 * Состояние Той для студии: `am broadcast --user N -f 32 -n ru.bz3x.assistant/.StatusReceiver` печатает в ответе
 * `sha=…;mic=1;overlay=1;carui=1;on=1;ru=1;labels=12;missed=3`. На Android 11 shell не читает папку приложения у водителя (второй пользователь),
 * а экран состояния не снимается uiautomator: он обновляется каждые 0,7 с. Отправителю нужно право DUMP: оно есть у
 * adb shell и не даётся обычным приложениям. Сам ключ не отдаётся, только его SHA-256.
 */
class StatusReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        fun flag(ok: Boolean) = if (ok) "1" else "0"
        if (!Toy.ready(ctx)) {
            resultCode = Activity.RESULT_CANCELED
            resultData = "error=водитель не разблокирован"
            return
        }
        val acs = Settings.Secure.getString(ctx.contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES) ?: ""
        val car = ComponentName(ctx, CarUi::class.java).flattenToString()
        val token = Prefs.token
        resultCode = Activity.RESULT_OK
        resultData = listOf(
            "sha=" + (if (token.isBlank()) "" else tokenSha256(token)),
            "mic=" + flag(ctx.checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED),
            "overlay=" + flag(Settings.canDrawOverlays(ctx)),
            "carui=" + flag(acs.contains(car)),
            "on=" + flag(Prefs.enabled),
            "ru=" + flag(Prefs.screenRu),
            "labels=" + ScreenRu.shown,
            "missed=" + ScreenRu.misses,
        ).joinToString(";")
    }
}
