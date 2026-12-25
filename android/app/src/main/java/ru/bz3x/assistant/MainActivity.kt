package ru.bz3x.assistant

import android.Manifest
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.SeekBar
import android.widget.Switch
import android.widget.TextView
import java.util.concurrent.Executors

/**
 * Экран Той на магнитоле: готовность по пунктам, настройки, обучение кнопкам экранов. Экран открыт всем
 * приложениям, поэтому из Intent берётся только флаг quiet (экран сразу закрывается). Ключ облака и адреса
 * студия передаёт через ConfigReceiver, закрытый правом DUMP.
 */
class MainActivity : ToyScreen() {
    private val ui = Handler(Looper.getMainLooper())
    private val bg = Executors.newSingleThreadExecutor()
    private lateinit var status: TextView
    private lateinit var checks: TextView
    private lateinit var log: TextView
    private lateinit var learn: Button
    private lateinit var power: Switch
    private var cloud = "не проверено"

    private val bgColor = 0xFF0E1418.toInt()
    private val panel = 0xFF151D22.toInt()
    private val text = 0xFFE3EBEF.toInt()
    private val mute = 0xFF8B9AA3.toInt()
    private val acc = 0xFF4CC3C9.toInt()

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        Toy.ready(this)
        val quiet = take(intent)
        VoiceService.start(this)
        if (quiet) {
            // Запуск при загрузке или от студии: служба стартует, пока экран на переднем плане, и экран закрывается.
            ui.postDelayed({ finish() }, 1500)
            return
        }
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            ask(Manifest.permission.RECORD_AUDIO, Manifest.permission.READ_CONTACTS, Manifest.permission.CALL_PHONE, Manifest.permission.ACCESS_FINE_LOCATION)
        }
        build()
        tick()
    }

    override fun onNewIntent(i: Intent) {
        super.onNewIntent(i)
        if (take(i)) finish()
    }

    /** Из открытого Intent берётся только quiet. Ключ и адреса, присланные так, отбрасываются с записью в журнал. */
    private fun take(i: Intent?): Boolean {
        val e = i?.extras ?: return false
        val ignored = listOf("token", "base", "home", "work", "navigator").filter { e.containsKey(it) }
        if (ignored.isNotEmpty()) Journal.w("setup", "экран не принимает настройки (${ignored.joinToString()}): их передаёт ConfigReceiver")
        return e.getBoolean("quiet", false)
    }

    private fun build() {
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(32), dp(28), dp(32), dp(32))
            setBackgroundColor(bgColor)
        }
        root.addView(TextView(this).apply {
            this.text = "Той"
            textSize = 34f
            letterSpacing = -0.03f
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(this@MainActivity.text)
        })
        status = label(18f, acc).also { root.addView(it) }
        power = Switch(this).apply {
            this.text = "Той включён"
            textSize = 19f
            setTextColor(this@MainActivity.text)
            isChecked = Prefs.enabled
            minHeight = dp(64)
            setOnCheckedChangeListener { _, v -> enable(v) }
        }
        root.addView(power)
        root.addView(label(15f, mute).apply {
            this.text = "Выключенный Той не слушает микрофон, его кнопка и уведомление пропадают, после включения машины он не запускается. Включить его снова можно этим же переключателем. Фраза «Той, выключись» тоже выключает."
        })
        root.addView(Switch(this).apply {
            this.text = "Переводить китайские надписи на экране"
            textSize = 19f
            setTextColor(this@MainActivity.text)
            isChecked = Prefs.screenRu
            minHeight = dp(64)
            setOnCheckedChangeListener { _, v ->
                Prefs.screenRu = v
                Journal.w("screen", if (v) "перевод экрана включён" else "перевод экрана выключен")
                CarUi.self?.screenChanged()
            }
        })
        root.addView(label(15f, mute).apply { this.text = "Русский текст показывается поверх китайского в штатных приложениях машины. Сами приложения не меняются." })
        root.addView(button("Что пишет приборка") { go(Intent(this, MeterActivity::class.java)) })
        root.addView(label(15f, mute).apply { this.text = "Скажите «Той» и команду, как водителю. Кнопка в правом верхнем углу экрана тоже включает слух." })

        val row = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(0, dp(16), 0, dp(8)) }
        row.addView(button("Говорить") { VoiceService.self?.talk() })
        row.addView(button("Проверить голос") { say("Привет. Я Той. Слышу вас и говорю этим голосом.") })
        row.addView(button("Проверить облако") { bg.execute { cloud = Brain(this).health(); ui.post { tick(false) } } })
        root.addView(row)

        root.addView(section("Готовность"))
        checks = label(16f, text).also { root.addView(it) }
        val fix = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(0, dp(8), 0, 0) }
        fix.addView(button("Спецвозможности") { go(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) })
        fix.addView(button("Поверх окон") { go(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION)) })
        fix.addView(button("Уведомления") { go(Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)) })
        root.addView(fix)

        root.addView(section("Настройки"))
        root.addView(Switch(this).apply {
            this.text = "Откликаться на «Той»"
            textSize = 17f
            setTextColor(this@MainActivity.text)
            isChecked = Prefs.wake
            minHeight = dp(56)
            setOnCheckedChangeListener { _, v -> Prefs.wake = v; VoiceService.self?.refresh() }
        })
        root.addView(field("Адрес дома", Prefs.home) { Prefs.home = it })
        root.addView(field("Адрес работы", Prefs.work) { Prefs.work = it })
        val navBtn = button("") {}
        fun navText() { navBtn.text = "Навигатор: " + if (Prefs.navigator == "2gis") "2ГИС" else "Яндекс Навигатор" }
        navText()
        navBtn.setOnClickListener { Prefs.navigator = if (Prefs.navigator == "2gis") "yandex" else "2gis"; navText() }
        root.addView(navBtn)
        val micBtn = button("") {}
        val mics = listOf(6 to "распознавание речи", 1 to "обычный микрофон", 7 to "связь (эхоподавление)")
        fun micText() { micBtn.text = "Микрофон: " + (mics.firstOrNull { it.first == Prefs.mic }?.second ?: Prefs.mic.toString()) }
        micText()
        micBtn.setOnClickListener {
            val i = mics.indexOfFirst { it.first == Prefs.mic }
            Prefs.mic = mics[(i + 1) % mics.size].first
            micText()
            restart()
        }
        root.addView(micBtn)
        root.addView(label(15f, mute).apply { this.text = "Скорость голоса" })
        root.addView(SeekBar(this).apply {
            max = 50
            progress = ((Prefs.speed - 0.8f) * 100).toInt().coerceIn(0, 50)
            minimumHeight = dp(48)
            setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
                override fun onProgressChanged(s: SeekBar, p: Int, user: Boolean) { if (user) Prefs.speed = 0.8f + p / 100f }
                override fun onStartTrackingTouch(s: SeekBar) {}
                override fun onStopTrackingTouch(s: SeekBar) { say("Так звучит эта скорость.") }
            })
        })

        root.addView(section("Обучение кнопкам машины"))
        root.addView(label(15f, mute).apply {
            this.text = "На стоянке скажите «Той, научись включать обогрев руля», нажмите рукой нужные кнопки и скажите «Той, готово». Той запомнит нажатия и дальше будет делать это голосом. Запись экранов на 15 минут нужна для разбора: программа переноса забирает её кнопкой 2."
        })
        learn = button("") { Prefs.learnUntil = if (learning()) 0 else System.currentTimeMillis() + 15 * 60_000; tick(false) }
        root.addView(learn)

        root.addView(section("Последние фразы"))
        log = label(15f, text).also { root.addView(it) }
        setContentView(ScrollView(this).apply { setBackgroundColor(bgColor); addView(root) })
    }

    private fun learning() = System.currentTimeMillis() < Prefs.learnUntil

    /** Переключатель «Той включён». */
    private fun enable(on: Boolean) {
        if (on == Prefs.enabled) return
        if (on) {
            Prefs.enabled = true
            Journal.w("toy", "включён на экране")
            VoiceService.start(this)
        } else {
            val service = VoiceService.self
            if (service != null) service.turnOff("на экране") else {
                Prefs.enabled = false
                Prefs.learnUntil = 0
                Journal.w("toy", "выключен на экране")
            }
            stopService(Intent(this, VoiceService::class.java))
        }
        tick(false)
    }

    private fun restart() {
        stopService(Intent(this, VoiceService::class.java))
        // Не через ui: экран могут закрыть раньше, а служба всё равно должна подняться.
        val app = applicationContext
        Handler(Looper.getMainLooper()).postDelayed({ VoiceService.start(app) }, 500)
    }

    private fun say(t: String) {
        if (!Prefs.enabled) return
        startService(Intent(this, VoiceService::class.java).setAction(VoiceService.ACTION_SAY).putExtra("text", t))
    }

    private fun tick(loop: Boolean = true) {
        if (!::status.isInitialized || isDestroyed) return
        // Той мог выключиться голосом, пока экран открыт: переключатель показывает то, что сохранено.
        if (power.isChecked != Prefs.enabled) power.isChecked = Prefs.enabled
        status.put(
            if (!Prefs.enabled) "Выключен"
            else VoiceService.state.title + if (VoiceService.partial.isNotBlank() && VoiceService.state == VoiceService.State.LISTENING) ": " + VoiceService.partial else ""
        )
        fun mark(ok: Boolean, s: String) = (if (ok) "✓ " else "✗ ") + s
        val acs = Settings.Secure.getString(contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES) ?: ""
        val nls = Settings.Secure.getString(contentResolver, "enabled_notification_listeners") ?: ""
        val car = ComponentName(this, CarUi::class.java).flattenToString()
        val nav = ComponentName(this, ru.bz3x.assistant.cluster.NavListener::class.java).flattenToString()
        checks.put(listOf(
            mark(checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED, "микрофон"),
            mark(Settings.canDrawOverlays(this), "кнопка поверх экрана"),
            mark(acs.contains(car), "кнопки машины (спецвозможности)"),
            mark(nls.contains(nav), "подсказки навигатора на приборку"),
            mark(checkSelfPermission(Manifest.permission.READ_CONTACTS) == PackageManager.PERMISSION_GRANTED, "контакты для звонков"),
            mark(Prefs.token.isNotBlank(), "ключ облака"),
            "• " + cloud,
            "• " + VoiceService.info(),
        ).joinToString("\n"))
        learn.put(if (learning()) "Обучение идёт, осталось ${(Prefs.learnUntil - System.currentTimeMillis()) / 60_000 + 1} мин. Остановить" else "Начать обучение на 15 минут")
        log.put(synchronized(VoiceService.lines) { VoiceService.lines.toList().takeLast(12).joinToString("\n") }.ifBlank { "Пока тихо." })
        if (loop) ui.postDelayed({ tick() }, 700)
    }

    // ---------- элементы ----------

    /**
     * Текст меняется, только если стал другим: экран обновляется каждые 0,7 с, и без этого каждая перерисовка шла
     * в спецвозможности (uiautomator не мог снять экран, магнитола зря тратила процессор).
     */
    private fun TextView.put(s: CharSequence) {
        if (this.text.toString() != s.toString()) this.text = s
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun label(size: Float, color: Int) = TextView(this).apply {
        textSize = size
        setTextColor(color)
        setLineSpacing(0f, 1.35f)
        setPadding(0, dp(6), 0, dp(6))
    }

    private fun section(t: String) = TextView(this).apply {
        text = t
        textSize = 20f
        setTypeface(typeface, Typeface.BOLD)
        setTextColor(this@MainActivity.text)
        setPadding(0, dp(28), 0, dp(8))
    }

    private fun button(t: String, f: () -> Unit) = Button(this).apply {
        text = t
        isAllCaps = false
        textSize = 16f
        setTextColor(this@MainActivity.text)
        minHeight = dp(56)
        background = GradientDrawable().apply { cornerRadius = dp(12).toFloat(); setColor(panel); setStroke(dp(1), 0x1ACDE1EB) }
        layoutParams = LinearLayout.LayoutParams(LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT).apply { setMargins(0, dp(6), dp(12), dp(6)) }
        setPadding(dp(20), 0, dp(20), 0)
        setOnClickListener { f() }
    }

    private fun field(hint: String, value: String, save: (String) -> Unit): View {
        val box = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(0, dp(8), 0, 0) }
        box.addView(label(15f, mute).apply { text = hint })
        val e = EditText(this).apply {
            setText(value)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            setTextColor(this@MainActivity.text)
            setHintTextColor(mute)
            this.hint = "улица, дом, город"
            gravity = Gravity.CENTER_VERTICAL
            minHeight = dp(52)
            setOnFocusChangeListener { v, has -> if (!has) save((v as EditText).text.toString()) }
        }
        box.addView(e)
        return box
    }

    /** Без этого обновление раз в 0,7 с продолжалось бы и после закрытия экрана. */
    override fun onDestroy() {
        ui.removeCallbacksAndMessages(null)
        bg.shutdownNow()
        super.onDestroy()
    }

    override fun onPause() {
        currentFocus?.clearFocus()
        super.onPause()
    }
}
