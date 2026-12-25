package ru.bz3x.assistant

import android.annotation.SuppressLint
import android.content.Context
import android.location.Location
import android.location.LocationManager
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class Action(val type: String, val target: String = "", val value: Double? = null, val text: String = "") {
    override fun toString() = listOf(type, target, value?.toString() ?: "", text).filter { it.isNotEmpty() }.joinToString(" ")

    companion object {
        fun of(o: JSONObject) = Action(
            o.optString("type"),
            o.optString("target"),
            if (o.has("value") && !o.isNull("value")) o.optDouble("value").takeIf { !it.isNaN() } else null,
            o.optString("text"),
        )
    }
}

class Reply(val ok: Boolean, val say: String, val actions: List<Action>, val model: String = "", val error: String = "")

/** Облако Той (контракт docs/CONTRACT.md в D:\toy) и быстрые службы без нейросети: погода, город. */
class Brain(private val ctx: Context) {
    private val history = ArrayDeque<JSONObject>()
    private val webCache = HashMap<String, Pair<Long, String>>()
    private var place: Pair<Long, String> = 0L to ""
    private var weatherCache = HashMap<String, Pair<Long, JSONObject>>()
    var recentPlace = ""
    var recentAt = 0L

    // Порог соединения 2 с (ТЗ): в машине связь пропадает, ждать дольше бессмысленно.
    private fun post(path: String, body: JSONObject, readMs: Int = 15000): Pair<Int, JSONObject> {
        val c = URL(Prefs.base + path).openConnection() as HttpURLConnection
        c.connectTimeout = 2000
        c.readTimeout = readMs
        c.requestMethod = "POST"
        c.doOutput = true
        c.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        c.setRequestProperty("Authorization", "Bearer " + Prefs.token)
        c.setRequestProperty("X-Toy-Client", "toy-android/" + BuildConfigLite.version(ctx))
        c.setRequestProperty("X-Device-Id", Prefs.device)
        try {
            c.outputStream.use { it.write(body.toString().toByteArray()) }
            val code = c.responseCode
            val text = (if (code < 400) c.inputStream else c.errorStream)?.bufferedReader()?.readText() ?: "{}"
            return code to (try { JSONObject(text) } catch (_: Exception) { JSONObject() })
        } finally {
            c.disconnect()
        }
    }

    private fun get(url: String, ms: Int = 6000): JSONObject {
        val c = URL(url).openConnection() as HttpURLConnection
        c.connectTimeout = 2500
        c.readTimeout = ms
        c.setRequestProperty("User-Agent", "ToyCarAssistant/1.0")
        try {
            return JSONObject(c.inputStream.bufferedReader().readText())
        } finally {
            c.disconnect()
        }
    }

    fun remember(role: String, text: String) {
        history.addLast(JSONObject().put("role", role).put("text", text))
        while (history.size > 12) history.removeFirst()
    }

    fun forgetLast() {
        if (history.isNotEmpty()) history.removeLast()
    }

    fun ask(text: String, context: JSONObject): Reply {
        if (Prefs.token.isBlank()) return Reply(false, "Нет ключа облака. Его ставит программа переноса.", emptyList(), error = "no-token")
        remember("user", text)
        return try {
            val (code, d) = post("/", JSONObject().put("messages", JSONArray(history.toList())).put("context", context))
            if (code != 200) {
                forgetLast()
                val say = when (code) {
                    401, 403 -> "Облако не принимает ключ Той."
                    429 -> "Облако просит подождать минуту."
                    else -> d.optString("say").ifBlank { "Облако не ответило." }
                }
                return Reply(false, say, emptyList(), error = "http-$code")
            }
            val acts = d.optJSONArray("actions")?.let { a -> (0 until a.length()).map { Action.of(a.getJSONObject(it)) } } ?: emptyList()
            Reply(true, d.optString("say"), acts, d.optString("m"))
        } catch (t: Throwable) {
            forgetLast()
            Journal.w("brain", "сеть: $t")
            Reply(false, "Нет связи с облаком.", emptyList(), error = "net")
        }
    }

    /** Поиск в интернете через облако. Одинаковый вопрос 15 минут берётся из памяти. */
    fun web(q: String, question: String, context: JSONObject): String {
        val key = q.lowercase().trim()
        webCache[key]?.let { if (System.currentTimeMillis() - it.first < 15 * 60_000) return it.second }
        return try {
            val (code, d) = post("/web", JSONObject().put("q", q).put("question", question).put("context", context), 20000)
            val say = d.optString("say")
            if (code == 200 && say.isNotBlank()) webCache[key] = System.currentTimeMillis() to say
            say.ifBlank { "Поиск ничего не нашёл." }
        } catch (t: Throwable) {
            Journal.w("brain", "поиск: $t")
            "Поиск не ответил, нет связи."
        }
    }

    fun health(): String = try {
        val c = URL(Prefs.base + "/health").openConnection() as HttpURLConnection
        c.connectTimeout = 3000
        c.readTimeout = 8000
        c.setRequestProperty("Authorization", "Bearer " + Prefs.token)
        val code = c.responseCode
        c.disconnect()
        if (code == 200) "облако отвечает" else "облако: код $code"
    } catch (t: Throwable) {
        "нет связи с облаком"
    }

    @SuppressLint("MissingPermission")
    fun location(): Location? = try {
        val lm = ctx.getSystemService(LocationManager::class.java)
        listOf(LocationManager.GPS_PROVIDER, LocationManager.NETWORK_PROVIDER, LocationManager.PASSIVE_PROVIDER)
            .mapNotNull { p -> try { lm.getLastKnownLocation(p) } catch (_: Throwable) { null } }
            .maxByOrNull { it.time }
    } catch (_: Throwable) {
        null
    }

    /** Город по координатам (OpenStreetMap), раз в 10 минут. Координаты округлены до сотых, как в облаке. */
    fun city(): String {
        if (System.currentTimeMillis() - place.first < 10 * 60_000) return place.second
        val l = location() ?: return place.second
        return try {
            val d = get(String.format(Locale.US, "https://nominatim.openstreetmap.org/reverse?format=json&zoom=10&accept-language=ru&lat=%.2f&lon=%.2f", l.latitude, l.longitude))
            val a = d.optJSONObject("address")
            val c = a?.optString("city")?.ifBlank { null } ?: a?.optString("town")?.ifBlank { null } ?: a?.optString("village") ?: ""
            place = System.currentTimeMillis() to c
            c
        } catch (_: Throwable) {
            place.second
        }
    }

    fun context(car: CarApi, features: List<String>): JSONObject {
        val tel = JSONObject()
        car.speed()?.let { tel.put("speed", it.toInt()) }
        car.battery()?.let { tel.put("battery", it) }
        car.rangeKm()?.let { tel.put("range", it) }
        car.outside()?.let { tel.put("outside", it.toInt()) }
        car.cabinSet()?.let { tel.put("cabin", it.toInt()) }
        city().takeIf { it.isNotBlank() }?.let { tel.put("city", it) }
        location()?.let { tel.put("lat", it.latitude).put("lon", it.longitude) }
        val ctx = JSONObject()
            .put("date", SimpleDateFormat("d MMMM yyyy, HH:mm", Locale("ru")).format(Date()))
            .put("telemetry", tel)
            .put("features", JSONArray(features))
            // Выученные водителем команды: облако выбирает из них, если фраза сказана своими словами.
            .put("taught", JSONArray(CarUi.self?.custom() ?: emptyList<String>()))
        if (System.currentTimeMillis() - recentAt < 120_000 && recentPlace.isNotBlank()) {
            ctx.put("recent", JSONObject().put("place", recentPlace).put("city", tel.optString("city")))
        }
        return ctx
    }

    // ---------- погода: Open-Meteo, без ключа, прогноз до 16 дней, кэш 30 минут ----------

    fun weather(cityName: String, days: Int): String {
        val (lat, lon, name) = if (cityName.isNotBlank()) {
            val g = try {
                get("https://geocoding-api.open-meteo.com/v1/search?count=1&language=ru&name=" + URLEncoder.encode(cityName, "UTF-8"))
            } catch (_: Throwable) {
                return "Погода не отвечает, нет связи."
            }
            val r = g.optJSONArray("results")?.optJSONObject(0) ?: return "Не знаю города $cityName."
            Triple(r.getDouble("latitude"), r.getDouble("longitude"), r.optString("name", cityName))
        } else {
            val l = location() ?: return "Не вижу, где машина: нет координат."
            Triple(l.latitude, l.longitude, city())
        }
        val key = String.format(Locale.US, "%.2f,%.2f", lat, lon)
        val data = weatherCache[key]?.takeIf { System.currentTimeMillis() - it.first < 30 * 60_000 }?.second ?: try {
            get(String.format(Locale.US, "https://api.open-meteo.com/v1/forecast?latitude=%.3f&longitude=%.3f&current=temperature_2m,weather_code,wind_speed_10m&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code&timezone=auto&forecast_days=16&wind_speed_unit=ms", lat, lon))
                .also { weatherCache[key] = System.currentTimeMillis() to it }
        } catch (_: Throwable) {
            return "Погода не отвечает, нет связи."
        }
        val where = if (name.isNotBlank()) " в городе $name" else ""
        if (days <= 0) {
            val c = data.optJSONObject("current") ?: return "Погода не пришла."
            val t = Math.round(c.optDouble("temperature_2m")).toInt()
            val w = Math.round(c.optDouble("wind_speed_10m")).toInt()
            return "Сейчас$where ${Words.deg(t)}, ${sky(c.optInt("weather_code"))}, ветер $w " + Words.plural(w.toLong(), "метр", "метра", "метров") + " в секунду."
        }
        val d = data.optJSONObject("daily") ?: return "Прогноз не пришёл."
        val i = days.coerceAtMost(15)
        val max = Math.round(d.getJSONArray("temperature_2m_max").optDouble(i)).toInt()
        val min = Math.round(d.getJSONArray("temperature_2m_min").optDouble(i)).toInt()
        val rain = d.getJSONArray("precipitation_probability_max").optInt(i)
        val day = when (i) { 1 -> "Завтра"; 2 -> "Послезавтра"; else -> "Через $i " + Words.plural(i.toLong(), "день", "дня", "дней") }
        return "$day$where от ${Words.deg(min)} до ${Words.deg(max)}, ${sky(d.getJSONArray("weather_code").optInt(i))}, вероятность осадков $rain " + Words.plural(rain.toLong(), "процент", "процента", "процентов") + "."
    }

    private fun sky(code: Int) = when (code) {
        0 -> "ясно"
        1, 2 -> "переменная облачность"
        3 -> "пасмурно"
        45, 48 -> "туман"
        in 51..57 -> "морось"
        in 61..67 -> "дождь"
        in 71..77 -> "снег"
        in 80..82 -> "ливень"
        85, 86 -> "снегопад"
        in 95..99 -> "гроза"
        else -> "облачно"
    }
}

object BuildConfigLite {
    fun version(ctx: Context): String = try {
        ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName ?: "1"
    } catch (_: Throwable) {
        "1"
    }
}
