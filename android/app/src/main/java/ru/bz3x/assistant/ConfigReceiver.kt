package ru.bz3x.assistant

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import org.json.JSONObject
import java.io.File

/**
 * Настройки от студии: `am broadcast --user N -f 32 -n ru.bz3x.assistant/.ConfigReceiver --es token <ключ>`
 * и по желанию `--es home`, `--es work`, `--es navigator yandex|2gis`. Отправителю нужно право DUMP: оно есть
 * у adb shell и не даётся обычным приложениям. Ответ: result=-1 и JSON {"sha": SHA-256 принятого ключа,
 * "version": versionCode}; при ошибке result=0 и {"error": текст}. Сам ключ в ответ и в журнал не попадает.
 */
class ConfigReceiver : BroadcastReceiver() {
    override fun onReceive(ctx: Context, intent: Intent) {
        val answer = JSONObject()
        if (!Toy.ready(ctx)) {
            fail(answer.put("error", "водитель не разблокирован: хранилище приложения закрыто"))
            return
        }
        val token = intent.getStringExtra("token")?.trim()
        if (token != null && token.isEmpty()) {
            fail(answer.put("error", "пустой ключ облака"))
            return
        }
        val navigator = intent.getStringExtra("navigator")
        if (navigator != null && navigator !in NAVIGATORS) {
            fail(answer.put("error", "навигатор $navigator не поддерживается: ${NAVIGATORS.joinToString()}"))
            return
        }
        intent.getStringExtra("home")?.let { Prefs.home = it }
        intent.getStringExtra("work")?.let { Prefs.work = it }
        navigator?.let { Prefs.navigator = it }
        if (token != null) {
            Prefs.token = token
            Journal.w("setup", "ключ облака получен от студии")
            writeTokenMarker(ctx, token)?.let { answer.put("marker_error", it) }
        }
        val current = Prefs.token
        answer.put("sha", if (current.isBlank()) "" else tokenSha256(current))
        answer.put("version", versionCode(ctx))
        resultCode = Activity.RESULT_OK
        resultData = answer.toString()
    }

    private fun fail(answer: JSONObject) {
        Journal.w("setup", "настройки от студии не приняты: ${answer.optString("error")}")
        resultCode = Activity.RESULT_CANCELED
        resultData = answer.toString()
    }

    companion object {
        val NAVIGATORS = listOf("yandex", "2gis")

        private fun versionCode(ctx: Context): Long =
            ctx.packageManager.getPackageInfo(ctx.packageName, 0).longVersionCode
    }
}

/**
 * SHA-256 ключа в папке приложения: студия по нему видит, что ключ принят, и не шлёт его повторно.
 * Возвращает текст ошибки, если отметку записать не удалось (ключ при этом принят).
 */
fun writeTokenMarker(ctx: Context, token: String): String? {
    val dir = ctx.getExternalFilesDir(null) ?: return "общее хранилище не подключено"
    return try {
        File(dir, "token.sha256").writeText(tokenSha256(token) + "\n")
        null
    } catch (x: Exception) {
        Journal.w("setup", "отметка ключа не записана: ${x.javaClass.simpleName}")
        x.javaClass.simpleName
    }
}
