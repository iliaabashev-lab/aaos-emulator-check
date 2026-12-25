package ru.bz3x.assistant

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.net.Uri
import android.provider.ContactsContract
import android.provider.Settings
import android.view.KeyEvent

/**
 * Исполнение действий. Порядок для функций машины: права машины (CarApi) → кнопки родных экранов (CarUi) →
 * честный ответ «не получилось». Успех не изображается: ТЗ запрещает скрытые заглушки.
 */
class Hands(private val ctx: Context, private val car: CarApi, private val brain: Brain) {
    class Outcome(val say: String, val ok: Boolean = true, val call: Call? = null, val web: String? = null)
    class Call(val name: String, val number: String)

    private val am = ctx.getSystemService(AudioManager::class.java)

    /** Типы, которые Той умеет: уходят в облако как список функций машины. */
    val features = listOf(
        "climate", "seat_heat", "seat_vent", "seat", "window", "tailgate", "mirrors", "lock", "sunshade", "charge_port",
        "lights", "drive", "camera", "charger", "custom", "media", "volume", "navigate", "app", "call", "car_status", "weather", "places", "screen", "connect", "web",
    )

    fun run(a: Action, question: String): Outcome = try {
        when (a.type) {
            "climate" -> climate(a)
            "seat_heat" -> seatHeat(a)
            "window" -> window(a)
            "tailgate", "seat" -> parkedOnly(a)
            "lights", "drive", "camera", "charger", "seat_vent", "sunshade", "custom" -> viaScreen(a, done(a))
            // Сложить зеркала, отпереть двери и открыть лючок можно только на стоянке.
            "mirrors" -> if (a.target == "fold") parkedOnly(a) else viaScreen(a, done(a))
            "lock" -> if (a.target == "unlock") parkedOnly(a) else viaScreen(a, done(a))
            "charge_port" -> parkedOnly(a)
            "media" -> media(a)
            "volume" -> volume(a)
            "navigate" -> navigate(a)
            "places" -> places(a)
            "app" -> app(a.text)
            "call" -> call(a.text)
            "car_status" -> status(a.text)
            "weather" -> Outcome(brain.weather(a.text, a.value?.toInt() ?: 0))
            "screen" -> screen(a)
            "connect" -> connect(a)
            "web" -> Outcome("", web = a.text.ifBlank { question })
            else -> Outcome("Этого я пока не умею.", false)
        }
    } catch (t: Throwable) {
        Journal.w("hands", "$a: $t")
        Outcome("Не получилось.", false)
    }

    // ---------- функции машины ----------

    private fun viaScreen(a: Action, okText: String): Outcome {
        val ui = CarUi.self
        if (ui == null) return Outcome("Служба кнопок машины выключена, сделайте рукой.", false)
        if (!ui.has(a.type, a.target, a.value, a.text)) return Outcome("Эту кнопку я ещё не знаю, сделайте рукой.", false)
        val r = ui.run(a.type, a.target, a.value, a.text)
        return if (r.ok) Outcome(okText) else Outcome("Не получилось нажать, сделайте рукой.", false)
    }

    private fun climate(a: Action): Outcome {
        val ok = when (a.target) {
            "purify" -> false
            else -> car.climate(a.target, a.value, a.text)
        }
        return if (ok) Outcome(done(a)) else viaScreen(a, done(a))
    }

    private fun seatHeat(a: Action): Outcome {
        val level = a.value?.toInt() ?: 2
        val b = Action(a.type, a.target.ifBlank { "driver" }, level.toDouble(), a.text)
        return if (car.seatHeat(b.target, level)) Outcome(done(b)) else viaScreen(b, done(b))
    }

    private fun window(a: Action): Outcome {
        val pct = (a.value ?: 100.0).toInt()
        // На ходу окно открывается не больше чем на четверть: остальное только на стоянке.
        val moving = car.parked() == false
        val p = if (moving && pct > 25) 25 else pct
        val b = Action("window", a.target.ifBlank { "all" }, p.toDouble())
        val res = if (car.window(b.target, p)) Outcome(done(b)) else viaScreen(b, done(b))
        return if (moving && pct > 25 && res.ok) Outcome("На ходу приоткрыл на четверть.") else res
    }

    private fun parkedOnly(a: Action): Outcome {
        val parked = car.parked()
        if (parked == false) return Outcome("Это только на стоянке.", false)
        if (parked == null && a.type == "tailgate" && a.target == "open") return Outcome("Не вижу, что машина стоит, поэтому багажник открывайте кнопкой.", false)
        return viaScreen(a, done(a))
    }

    private fun done(a: Action): String {
        val v = a.value
        val on = v == null || v > 0
        return when (a.type) {
            "climate" -> when (a.target) {
                "temp" -> "Ставлю ${Words.deg(v?.toInt() ?: 22)}" + when (a.text) { "passenger" -> " пассажиру."; "driver" -> " водителю."; else -> "." }
                "warmer" -> "Теплее на ${Words.deg(v?.toInt() ?: 1)}."
                "cooler" -> "Прохладнее на ${Words.deg(v?.toInt() ?: 1)}."
                "ac" -> if (on) "Кондиционер включён." else "Кондиционер выключен."
                "defrost" -> if (on) "Обдув стёкол включён." else "Обдув стёкол выключен."
                "recirc" -> if (on) "Рециркуляция включена." else "Рециркуляция выключена."
                "purify" -> if (on) "Очистка воздуха включена." else "Очистка воздуха выключена."
                "auto" -> "Климат в автоматическом режиме."
                "sync" -> if (on) "Одна температура для всех." else "Температура по зонам."
                "rear_defrost" -> if (on) "Обогрев заднего стекла включён." else "Обогрев заднего стекла выключен."
                "direction" -> "Воздух " + when (a.text) { "feet" -> "в ноги."; "face" -> "в лицо."; "windshield" -> "на лобовое стекло."; else -> "в лицо и в ноги." }
                "fan" -> "Вентилятор на ${v?.toInt()}."
                "fan_up" -> "Вентилятор сильнее."
                "fan_down" -> "Вентилятор слабее."
                "on" -> "Климат включён."
                "off" -> "Климат выключен."
                else -> "Готово."
            }
            "seat_heat" -> {
                val who = when (a.target) { "wheel" -> "руля"; "passenger" -> "сиденья пассажира"; else -> "сиденья" }
                if (v == 0.0) "Подогрев $who выключен." else "Подогрев $who на ${v?.toInt() ?: 2}."
            }
            "seat_vent" -> {
                val who = if (a.target == "passenger") "сиденья пассажира" else "сиденья"
                if (v == 0.0) "Вентиляция $who выключена." else if (v == null || v == 1.0) "Вентиляция $who включена." else "Вентиляция $who на ${v.toInt()}."
            }
            "mirrors" -> when (a.target) { "fold" -> "Складываю зеркала."; "unfold" -> "Раскладываю зеркала."; else -> if (on) "Обогрев зеркал включён." else "Обогрев зеркал выключен." }
            "lock" -> if (a.target == "unlock") "Отпираю двери." else "Запираю двери."
            "sunshade" -> if (a.target == "open") "Открываю шторку." else "Закрываю шторку."
            "charge_port" -> if (a.target == "open") "Открываю лючок зарядки." else "Закрываю лючок зарядки."
            "window" -> if (v == 0.0) "Закрываю." else if ((v ?: 100.0) >= 100) "Открываю." else "Приоткрываю."
            "tailgate" -> if (a.target == "open") "Открываю багажник." else "Закрываю багажник."
            "seat" -> if (a.target == "flat") "Раскладываю сиденья." else "Посадка ${v?.toInt() ?: 1}."
            "lights" -> if (a.target == "color") "Подсветка ${a.text}." else if (on) "Подсветка включена." else "Подсветка выключена."
            "drive" -> when (a.target) {
                "sport" -> "Спортивный режим."; "eco" -> "Экономичный режим."; "normal" -> "Обычный режим."
                "hold" -> if (on) "Автоудержание включено." else "Автоудержание выключено."
                else -> "Рекуперация изменена."
            }
            "camera" -> if (on) "Камеры на экране." else "Камеры выключены."
            "charger" -> if (on) "Беспроводная зарядка включена." else "Беспроводная зарядка выключена."
            else -> "Готово."
        }
    }

    // ---------- обычный Android ----------

    private fun key(code: Int) {
        am.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, code))
        am.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_UP, code))
    }

    private fun media(a: Action): Outcome = when (a.target) {
        "pause" -> { key(KeyEvent.KEYCODE_MEDIA_PAUSE); Outcome("Пауза.") }
        "next" -> { key(KeyEvent.KEYCODE_MEDIA_NEXT); Outcome("Следующий.") }
        "prev" -> { key(KeyEvent.KEYCODE_MEDIA_PREVIOUS); Outcome("Предыдущий.") }
        "source" -> if (a.text.isNotBlank()) app(a.text) else Outcome("Что включить?", false)
        else -> if (a.text.isNotBlank() && !Regex("музык", RegexOption.IGNORE_CASE).matches(a.text)) {
            val o = app(if (Regex("радио", RegexOption.IGNORE_CASE).containsMatchIn(a.text)) "радио" else "яндекс музыка")
            if (o.ok) Outcome("Включаю ${a.text}.") else o
        } else {
            key(KeyEvent.KEYCODE_MEDIA_PLAY)
            Outcome("Играю.")
        }
    }

    private fun volume(a: Action): Outcome {
        val s = AudioManager.STREAM_MUSIC
        val before = am.getStreamVolume(s)
        val max = am.getStreamMaxVolume(s)
        when (a.target) {
            "up" -> am.adjustStreamVolume(s, AudioManager.ADJUST_RAISE, AudioManager.FLAG_SHOW_UI)
            "down" -> am.adjustStreamVolume(s, AudioManager.ADJUST_LOWER, AudioManager.FLAG_SHOW_UI)
            "mute" -> am.adjustStreamVolume(s, AudioManager.ADJUST_MUTE, AudioManager.FLAG_SHOW_UI)
            "set" -> am.setStreamVolume(s, ((a.value ?: 50.0) / 100 * max).toInt().coerceIn(0, max), AudioManager.FLAG_SHOW_UI)
        }
        val after = am.getStreamVolume(s)
        // На части магнитол громкость ведёт машина, а не Android: тогда идём кнопками экрана.
        if (after == before && a.target != "mute" && !(a.target == "set" && after == ((a.value ?: 50.0) / 100 * max).toInt())) {
            if (CarUi.self?.has("volume", a.target, a.value, "") == true) return viaScreen(a, "Готово.")
        }
        return Outcome(when (a.target) { "up" -> "Громче."; "down" -> "Тише."; "mute" -> "Звук выключен."; else -> "Громкость ${a.value?.toInt()}." })
    }

    private fun navigate(a: Action): Outcome {
        var place = a.text.trim()
        if (Regex("^(дом|домой)$", RegexOption.IGNORE_CASE).matches(place)) {
            if (Prefs.home.isBlank()) return Outcome("Не знаю адрес дома. Скажите: «Той, мой дом» и адрес.", false)
            place = Prefs.home
        } else if (Regex("^(работа|на работу)$", RegexOption.IGNORE_CASE).matches(place)) {
            if (Prefs.work.isBlank()) return Outcome("Не знаю адрес работы. Скажите: «Той, моя работа» и адрес.", false)
            place = Prefs.work
        }
        if (place.isBlank()) return Outcome("Куда поедем?", false)
        brain.recentPlace = place
        brain.recentAt = System.currentTimeMillis()
        val which = a.target.ifBlank { Prefs.navigator }
        val q = Uri.encode(place)
        val tries = if (which == "2gis") listOf("dgis://2gis.ru/search/$q", "yandexnavi://map_search?text=$q")
        else listOf("yandexnavi://map_search?text=$q", "dgis://2gis.ru/search/$q")
        for (u in tries) {
            try {
                ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(u)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                val name = if (u.startsWith("dgis")) "2ГИС" else "Яндекс Навигатор"
                return Outcome("Ищу $place в приложении $name.")
            } catch (_: ActivityNotFoundException) {
            }
        }
        return Outcome("Нет навигатора: поставьте Яндекс Навигатор или 2ГИС.", false)
    }

    private fun places(a: Action): Outcome {
        val o = navigate(Action("navigate", "", null, a.text.ifBlank { "заправка" }))
        return if (o.ok) Outcome("Показываю ${a.text.ifBlank { "места" }} рядом в навигаторе.") else o
    }

    private val ALIASES = mapOf(
        "ютуб" to "youtube", "музык" to "музыка", "яндекс музык" to "музыка", "навигатор" to "навигатор",
        "карт" to "карты", "телефон" to "телефон", "настройк" to "настройки", "магазин" to "rustore", "рустор" to "rustore",
        "радио" to "радио", "камер" to "камера", "браузер" to "браузер", "телеграм" to "telegram", "ватсап" to "whatsapp",
    )

    private fun app(name: String): Outcome {
        val want = name.lowercase().trim()
        if (want.isBlank()) return Outcome("Какое приложение открыть?", false)
        val pm = ctx.packageManager
        val apps = pm.queryIntentActivities(Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER), 0)
        val alias = ALIASES.entries.firstOrNull { want.contains(it.key) }?.value ?: want
        val hit = apps.firstOrNull { it.loadLabel(pm).toString().lowercase() == want }
            ?: apps.firstOrNull { it.loadLabel(pm).toString().lowercase().contains(alias) }
            ?: apps.firstOrNull { it.activityInfo.packageName.lowercase().contains(alias.replace(" ", "")) }
            ?: return Outcome("Не нашёл приложение $name.", false)
        val intent = pm.getLaunchIntentForPackage(hit.activityInfo.packageName) ?: return Outcome("Не открывается $name.", false)
        ctx.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        return Outcome("Открываю ${hit.loadLabel(pm)}.")
    }

    @SuppressLint("Range")
    private fun call(name: String): Outcome {
        if (name.isBlank()) return Outcome("Кому позвонить?", false)
        if (ctx.checkSelfPermission(android.Manifest.permission.READ_CONTACTS) != android.content.pm.PackageManager.PERMISSION_GRANTED)
            return Outcome("Нет доступа к контактам.", false)
        val want = name.lowercase().trim()
        val c = ctx.contentResolver.query(
            ContactsContract.CommonDataKinds.Phone.CONTENT_URI,
            arrayOf(ContactsContract.CommonDataKinds.Phone.DISPLAY_NAME, ContactsContract.CommonDataKinds.Phone.NUMBER),
            null, null, null,
        ) ?: return Outcome("Контакты не читаются.", false)
        var best: Call? = null
        c.use {
            while (it.moveToNext()) {
                val n = it.getString(0) ?: continue
                val num = it.getString(1) ?: continue
                val l = n.lowercase()
                if (l == want) { best = Call(n, num); break }
                if (best == null && (l.contains(want) || want.contains(l) || l.startsWith(want.take(4)))) best = Call(n, num)
            }
        }
        val b = best ?: return Outcome("Нет контакта $name.", false)
        return Outcome("Звоню: ${b.name}. Скажите «отмена», если не надо.", call = b)
    }

    @SuppressLint("MissingPermission")
    fun dial(c: Call): Outcome = try {
        ctx.startActivity(Intent(Intent.ACTION_CALL, Uri.parse("tel:" + Uri.encode(c.number))).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        Outcome("")
    } catch (t: Throwable) {
        Journal.w("hands", "звонок: $t")
        Outcome("Звонок не прошёл.", false)
    }

    private fun status(what: String): Outcome {
        val w = what.lowercase()
        return when {
            w.contains("давлен") || w.contains("шин") -> car.tires().takeIf { it.isNotEmpty() }?.let { p ->
                Outcome("Давление в шинах: " + p.joinToString(", ") { String.format(java.util.Locale("ru"), "%.1f", it) } + " бара.")
            } ?: viaScreen(Action("car_status", "tires"), "Показываю давление в шинах.")
            w.contains("запас") || w.contains("хода") || w.contains("километр") -> car.rangeKm()?.let { Outcome("Запас хода $it " + Words.plural(it.toLong(), "километр", "километра", "километров") + ".") }
                ?: Outcome("Машина не отдаёт запас хода, он на приборке.", false)
            w.contains("скорост") -> car.speed()?.let { Outcome("Скорость ${it.toInt()} километров в час.") } ?: Outcome("Не вижу скорость.", false)
            w.contains("улиц") || w.contains("снаружи") || w.contains("за бортом") -> car.outside()?.let { Outcome("На улице ${Words.deg(it.toInt())}.") } ?: Outcome("Не вижу температуру снаружи.", false)
            else -> car.battery()?.let { Outcome("Заряд $it " + Words.plural(it.toLong(), "процент", "процента", "процентов") + ".") }
                ?: Outcome("Машина не отдаёт заряд, он на приборке.", false)
        }
    }

    private fun screen(a: Action): Outcome {
        if (!Settings.System.canWrite(ctx)) return viaScreen(a, "Готово.")
        val r = ctx.contentResolver
        val cur = Settings.System.getInt(r, Settings.System.SCREEN_BRIGHTNESS, 128)
        val next = when (a.target) {
            "brighter" -> cur + 40
            "darker" -> cur - 40
            "set" -> ((a.value ?: 50.0) / 100 * 255).toInt()
            "off" -> return viaScreen(a, "Экран выключен.")
            else -> cur
        }.coerceIn(10, 255)
        Settings.System.putInt(r, Settings.System.SCREEN_BRIGHTNESS_MODE, Settings.System.SCREEN_BRIGHTNESS_MODE_MANUAL)
        Settings.System.putInt(r, Settings.System.SCREEN_BRIGHTNESS, next)
        return Outcome(if (next > cur) "Ярче." else "Темнее.")
    }

    @SuppressLint("MissingPermission")
    private fun connect(a: Action): Outcome {
        val on = (a.value ?: 1.0) > 0
        if (a.target == "bluetooth") {
            val bt = BluetoothAdapter.getDefaultAdapter() ?: return Outcome("В машине нет Bluetooth.", false)
            @Suppress("DEPRECATION")
            val ok = if (on) bt.enable() else bt.disable()
            if (ok) return Outcome(if (on) "Bluetooth включён." else "Bluetooth выключен.")
        }
        val res = viaScreen(a, if (on) "Включаю." else "Выключаю.")
        if (res.ok) return res
        val panel = if (a.target == "wifi") Settings.Panel.ACTION_WIFI else Settings.ACTION_WIRELESS_SETTINGS
        return try {
            ctx.startActivity(Intent(panel).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            Outcome("Открыл настройки, переключите рукой.")
        } catch (_: Throwable) {
            res
        }
    }
}
