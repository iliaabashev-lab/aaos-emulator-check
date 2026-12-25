package ru.bz3x.assistant

import android.app.Application
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.SharedPreferences
import android.os.UserManager
import android.util.Log
import org.json.JSONArray
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID

class Toy : Application() {
    override fun onCreate() {
        super.onCreate()
        app = this
        if (ready(this)) return
        // BootReceiver поднимает процесс и до разблокировки водителя (LOCKED_BOOT_COMPLETED). Настройки лежат
        // в зашифрованном хранилище: до разблокировки getSharedPreferences бросает исключение.
        Log.i("Toy", "хранилище водителя закрыто: настройки откроются после разблокировки")
        registerReceiver(object : BroadcastReceiver() {
            override fun onReceive(c: Context, i: Intent) {
                if (ready(c)) {
                    try { c.applicationContext.unregisterReceiver(this) } catch (_: IllegalArgumentException) {}
                }
            }
        }, IntentFilter(Intent.ACTION_USER_UNLOCKED))
    }

    companion object {
        /** Контекст приложения: Application.onCreate идёт раньше любого экрана, службы и приёмника. */
        lateinit var app: Application
            private set

        @Volatile private var opened = false

        /** Открывает настройки и журнал, если водитель уже разблокирован. false: хранилище ещё закрыто. */
        @Synchronized
        fun ready(ctx: Context): Boolean {
            if (opened) return true
            if (!ctx.getSystemService(UserManager::class.java).isUserUnlocked) return false
            val c = ctx.applicationContext
            Prefs.init(c)
            Journal.init(c)
            opened = true
            return true
        }
    }
}

/** Журнал в папке приложения на общем хранилище: студия забирает его кнопкой 2 вместе со снимками экранов. */
object Journal {
    private var file: File? = null
    private val fmt = SimpleDateFormat("MM-dd HH:mm:ss", Locale.US)

    fun init(ctx: Context) {
        file = File(ctx.getExternalFilesDir(null) ?: ctx.filesDir, "toy.log")
    }

    @Synchronized
    fun w(tag: String, msg: String) {
        Log.i("Toy", "$tag: $msg")
        // Процесс мог подняться до разблокировки: тогда журнал открывается при первой записи после неё.
        val f = file ?: (if (Toy.ready(Toy.app)) file else null) ?: return
        try {
            if (f.length() > 512_000) f.renameTo(File(f.parentFile, "toy.old.log"))
            f.appendText("${fmt.format(Date())} $tag: $msg\n")
        } catch (_: Exception) {
        }
    }
}

/** Настройки и профиль водителя. Хранятся только в машине (ТЗ: контакты и профиль локально). */
object Prefs {
    const val DEFAULT_BASE = "https://toy.example.invalid"
    @Volatile private var store: SharedPreferences? = null

    // Открываются при первом обращении: служба кнопок или навигатора может подняться раньше, чем приёмник
    // разблокировки вызовет Toy.ready.
    private val sp: SharedPreferences
        get() = store ?: open(Toy.app)

    @Synchronized
    fun init(ctx: Context) {
        if (store == null) open(ctx)
    }

    @Synchronized
    private fun open(ctx: Context): SharedPreferences {
        store?.let { return it }
        val p = ctx.applicationContext.getSharedPreferences("toy", Context.MODE_PRIVATE)
        if (p.getString("device", "").isNullOrEmpty()) p.edit().putString("device", UUID.randomUUID().toString()).apply()
        // Версия 8 брала адрес облака из экрана, открытого всем приложениям. Подменённый так адрес
        // получал бы ключ облака, поэтому сохранённое значение стирается.
        if (p.contains("base")) p.edit().remove("base").apply()
        store = p
        return p
    }

    private fun s(k: String, d: String = "") = sp.getString(k, d) ?: d
    private fun put(k: String, v: String) = sp.edit().putString(k, v).apply()

    // Ключ пишется на диск сразу (commit): студия вскоре перезагружает магнитолу.
    var token: String get() = s("token"); set(v) { sp.edit().putString("token", v.trim()).commit() }
    /** Адрес облака постоянный: ключ уходит только на него. */
    val base: String get() = DEFAULT_BASE
    val device: String get() = s("device")
    var home: String get() = s("home"); set(v) = put("home", v.trim())
    var work: String get() = s("work"); set(v) = put("work", v.trim())
    var navigator: String get() = s("navigator", "yandex"); set(v) = put("navigator", v)
    var wake: Boolean get() = sp.getBoolean("wake", true); set(v) = sp.edit().putBoolean("wake", v).apply()
    /**
     * Той включён. Водитель выключает его переключателем на экране Той или фразой «Той, выключись»: служба голоса
     * останавливается и не стартует с машиной, пока его не включат на том же экране. Пишется сразу (commit):
     * служба останавливается следом.
     */
    var enabled: Boolean get() = sp.getBoolean("enabled", true); set(v) { sp.edit().putBoolean("enabled", v).commit() }
    /** Перевод китайских надписей на экране (ScreenRu). Работает и при выключенном голосе. */
    var screenRu: Boolean get() = sp.getBoolean("screen_ru", true); set(v) { sp.edit().putBoolean("screen_ru", v).commit() }
    var speed: Float get() = sp.getFloat("speed", 1.0f); set(v) = sp.edit().putFloat("speed", v).apply()
    var mic: Int get() = sp.getInt("mic", 6); set(v) = sp.edit().putInt("mic", v).apply()
    var learnUntil: Long get() = sp.getLong("learn", 0); set(v) = sp.edit().putLong("learn", v).apply()
    var temp: Int get() = sp.getInt("temp", 0); set(v) = sp.edit().putInt("temp", v).apply()

    fun facts(): List<String> = try {
        val a = JSONArray(s("facts", "[]")); (0 until a.length()).map { a.getString(it) }
    } catch (_: Exception) {
        emptyList()
    }

    fun addFact(f: String) {
        val list = (facts() + f.trim()).takeLast(30)
        put("facts", JSONArray(list).toString())
    }

    fun forgetFacts() = put("facts", "[]")
}
