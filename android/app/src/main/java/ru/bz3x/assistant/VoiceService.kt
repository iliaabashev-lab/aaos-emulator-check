package ru.bz3x.assistant

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException

/**
 * Сердце Той: служба на переднем плане держит микрофон, ведёт состояния и связывает слух, облако, руки и голос.
 * Состояния из ТЗ: покой (ждёт «Той»), слушание, обдумывание, речь, окно диалога, подтверждение звонка,
 * пауза звонка, сон (экран выключен — микрофон и нейросети остановлены).
 */
class VoiceService : Service(), Ear.Listener {
    enum class State(val title: String, val color: Int) {
        LOADING("Загрузка", 0xFF5C6B73.toInt()),
        IDLE("Жду «Той»", 0xFF2E3B42.toInt()),
        READY("Готов, нажмите кнопку", 0xFF2E3B42.toInt()),
        LISTENING("Слушаю", 0xFF4CC3C9.toInt()),
        THINKING("Думаю", 0xFFE0B45C.toInt()),
        SPEAKING("Говорю", 0xFF7BC96F.toInt()),
        DIALOG("Продолжайте", 0xFF4CC3C9.toInt()),
        CONFIRM("Звонить?", 0xFFE0745C.toInt()),
        CALL("Идёт звонок", 0xFF5C6B73.toInt()),
        SLEEP("Сон", 0xFF1A2226.toInt()),
        NO_MIC("Нет микрофона", 0xFFE0745C.toInt()),
        BROKEN("Слух не загрузился", 0xFFE0745C.toInt()),
    }

    private lateinit var ear: Ear
    private lateinit var mouth: Mouth
    private lateinit var brain: Brain
    private lateinit var car: CarApi
    private lateinit var hands: Hands
    private val work = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var running = false
    @Volatile private var asleep = false
    /** Служба остановлена: то, что ещё доделывают её потоки, не открывает микрофон и ничего не рисует. */
    @Volatile private var gone = false
    /** Слух не загрузился: микрофон не открывается, работают только набранные команды. */
    @Volatile private var broken = false
    @Volatile private var pendingCall: Hands.Call? = null
    private var audio: Thread? = null
    private var orb: View? = null

    private val screen = object : BroadcastReceiver() {
        override fun onReceive(c: Context, i: Intent) {
            when (i.action) {
                Intent.ACTION_SCREEN_OFF -> sleep(true)
                Intent.ACTION_SCREEN_ON, Intent.ACTION_USER_PRESENT -> sleep(false)
            }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        startForeground(1, note(State.LOADING))
        if (!Prefs.enabled) {
            // Систему подняла службу заново или её позвали в обход start(), а водитель Тоя выключил.
            Journal.w("toy", "выключен водителем: служба не запускается")
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return
        }
        car = CarApi(this)
        brain = Brain(this)
        mouth = Mouth(this)
        ear = Ear(this, this)
        hands = Hands(this, car, brain)
        self = this
        registerReceiver(screen, IntentFilter().apply {
            addAction(Intent.ACTION_SCREEN_OFF); addAction(Intent.ACTION_SCREEN_ON); addAction(Intent.ACTION_USER_PRESENT)
        })
        set(State.LOADING)
        job {
            car.connect()
            mouth.load()
            try {
                ear.load()
            } catch (t: Throwable) {
                Journal.w("ear", "слух не загрузился: $t")
                broken = true
            }
            // Тоя выключили, пока он загружался.
            if (gone) {
                mouth.close()
                car.close()
                return@job
            }
            if (broken) {
                idle()
                return@job
            }
            running = true
            startAudio()
            idle()
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!::ear.isInitialized) return START_NOT_STICKY
        when (intent?.action) {
            ACTION_TALK -> talk()
            ACTION_SAY -> intent.getStringExtra("text")?.let { t -> job { speak(t); idle() } }
            ACTION_ASK -> intent.getStringExtra("text")?.let { t -> onCommand(t) }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        gone = true
        running = false
        try { unregisterReceiver(screen) } catch (_: Exception) {}
        orb?.let { try { getSystemService(WindowManager::class.java).removeView(it) } catch (_: Exception) {} }
        if (self === this) self = null
        // Очередь команд и синтез не переживают службу: иначе поток держит микрофон и звук после остановки.
        work.shutdownNow()
        if (::mouth.isInitialized) mouth.close()
        if (::car.isInitialized) car.close()
        super.onDestroy()
    }

    /**
     * Работа в очереди службы. Ошибка в ней не роняет приложение: вместе с ним пропал бы и перевод экрана.
     * После остановки службы очередь закрыта, поздние события отбрасываются.
     */
    private fun job(f: () -> Unit) {
        try {
            work.execute {
                try {
                    f()
                } catch (t: Throwable) {
                    Journal.w("toy", "сбой: $t")
                    if (running || broken) idle()
                }
            }
        } catch (_: RejectedExecutionException) {
        }
    }

    // ---------- состояния ----------

    private fun set(s: State) {
        if (gone) return
        state = s
        main.post {
            if (gone) return@post
            getSystemService(NotificationManager::class.java).notify(1, note(s))
            showOrb(s)
        }
    }

    private fun idle() {
        if (asleep) return set(State.SLEEP)
        if (broken) return set(State.BROKEN)
        ear.wakeMode()
        set(if (Prefs.wake) State.IDLE else State.READY)
    }

    private fun sleep(on: Boolean) {
        asleep = on
        if (on) { ear.off(); mouth.stop(); set(State.SLEEP) } else if (running || broken) idle()
    }

    /**
     * Водитель выключил Тоя: микрофон закрывается, кнопка поверх экрана и уведомление пропадают, служба
     * останавливается и не стартует с машиной, пока Тоя не включат на его экране.
     */
    fun turnOff(why: String) {
        Prefs.enabled = false
        Prefs.learnUntil = 0
        Journal.w("toy", "выключен: $why")
        running = false
        main.post {
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }
    }

    /** Настройка отклика на имя изменилась: в покое применить сразу. */
    fun refresh() {
        if (state == State.IDLE || state == State.READY) idle()
    }

    /** Нажатие кнопки на экране или в уведомлении: слушать команду без имени. */
    fun talk() {
        if (!ear.ready || asleep) return
        mouth.stop()
        job {
            mouth.beep()
            ear.commandMode(8000)
            set(State.LISTENING)
        }
    }

    // ---------- события слуха (поток микрофона) ----------

    override fun onWake() {
        set(State.LISTENING)
        main.post { job { mouth.beep() } }
    }

    override fun onPartial(text: String) {
        partial = text
    }

    override fun onSilence() {
        val c = pendingCall
        if (c != null) {
            pendingCall = null
            job { hands.dial(c); set(State.CALL); idle() }
            return
        }
        main.post { idle() }
    }

    override fun onCommand(text: String) {
        ear.off()
        val c = pendingCall
        if (c != null) {
            pendingCall = null
            job {
                if (Router.parse(text) is Router.Hit.Cancel || Regex("отмен|не надо|не звони|стоп", RegexOption.IGNORE_CASE).containsMatchIn(text)) speak("Не звоню.")
                else hands.dial(c)
                idle()
            }
            return
        }
        job { handle(text) }
    }

    // ---------- обработка фразы ----------

    private fun log(who: String, text: String) {
        synchronized(lines) {
            lines.addLast("$who: $text")
            while (lines.size > 30) lines.removeFirst()
        }
        Journal.w(who, text)
    }

    private fun handle(text: String) {
        set(State.THINKING)
        log("Водитель", text)
        var dialog = true
        when (val hit = Router.parse(text)) {
            is Router.Hit.Cancel -> { CarUi.self?.teachCancel(); speak("Хорошо."); dialog = false }
            is Router.Hit.Off -> {
                CarUi.self?.teachCancel()
                speak("Выключаюсь. Включить меня снова можно на экране приложения Той.")
                turnOff("голосом")
                return
            }
            is Router.Hit.Teach -> { speak(teach(hit.action)); dialog = false }
            is Router.Hit.TeachDone -> { speak(taught()); dialog = false }
            is Router.Hit.Say -> speak(hit.text)
            is Router.Hit.Profile -> speak(profile(hit))
            is Router.Hit.Do -> dialog = act(hit.actions, text, "")
            null -> {
                val r = brain.ask(text, brain.context(car, hands.features))
                if (!r.ok) {
                    // Без облака работают только команды машины (уровень 1 ТЗ).
                    speak(r.say + if (r.error == "net") " Команды машины работают и без связи." else "")
                } else {
                    Journal.w("model", "${r.model}: ${r.actions.joinToString("; ")}")
                    dialog = act(r.actions, text, r.say)
                }
            }
        }
        if (pendingCall != null) {
            ear.commandMode(2500)
            set(State.CONFIRM)
            return
        }
        if (dialog && Prefs.wake && !asleep && !broken) {
            ear.commandMode(6000)
            set(State.DIALOG)
        } else idle()
    }

    /** Выполнить действия; ответ облака звучит первым, затем подтверждения и найденное в интернете. */
    private fun act(actions: List<Action>, question: String, say: String): Boolean {
        val outs = actions.map { hands.run(it, question) }
        val parts = mutableListOf<String>()
        if (say.isNotBlank()) parts += say
        // Облако уже подтвердило команды своим ответом: повторяем только ошибки, чтобы не говорить дважды.
        outs.filter { it.web == null && it.say.isNotBlank() && (say.isBlank() || !it.ok) }.forEach { parts += it.say }
        val answer = parts.joinToString(" ")
        if (answer.isNotBlank()) speak(answer)
        outs.firstOrNull { it.call != null }?.call?.let { pendingCall = it }
        outs.firstOrNull { it.web != null }?.let { o ->
            set(State.THINKING)
            if (say.isBlank()) speak("Секунду, гляну.", "filler")
            speak(brain.web(o.web!!, question, brain.context(car, hands.features)))
        }
        return true
    }

    /** Обучение кнопке: только на стоянке, чтобы водитель не отвлекался на экран в движении. */
    private fun teach(a: Action): String {
        val ui = CarUi.self ?: return "Сначала включите службу кнопок машины: Настройки, Спецвозможности, Той."
        if (car.parked() == false) return "Учусь только на стоянке. Остановитесь и скажите ещё раз."
        ui.teachStart(a)
        return "Показывайте. Нажимайте кнопки, как обычно, потом скажите: Той, готово."
    }

    private fun taught(): String {
        val n = CarUi.self?.teachDone() ?: -1
        return when {
            n < 0 -> "Хорошо."
            n == 0 -> "Нажатий я не увидел. Скажите: Той, научись, и покажите ещё раз."
            else -> "Запомнил, " + n + " " + Words.plural(n.toLong(), "нажатие", "нажатия", "нажатий") + ". Проверьте: скажите эту команду."
        }
    }

    private fun profile(h: Router.Hit.Profile): String = when (h.field) {
        "home" -> { Prefs.home = h.value; "Запомнил адрес дома: ${h.value}." }
        "work" -> { Prefs.work = h.value; "Запомнил адрес работы: ${h.value}." }
        "navigator" -> { Prefs.navigator = h.value; if (h.value == "2gis") "Буду вести через 2ГИС." else "Буду вести через Яндекс Навигатор." }
        else -> { Prefs.addFact(h.value); "Запомнил." }
    }

    private fun speak(text: String, key: String? = null) {
        if (text.isBlank()) return
        set(State.SPEAKING)
        log("Той", text)
        brain.remember("model", text)
        mouth.say(text, key)
    }

    // ---------- микрофон ----------

    @SuppressLint("MissingPermission")
    private fun startAudio() {
        audio = Thread({
            val rate = Ear.RATE
            val chunk = rate / 10
            val shorts = ShortArray(chunk)
            val floats = FloatArray(chunk)
            var rec: AudioRecord? = null
            var zeros = 0L
            val am = getSystemService(AudioManager::class.java)
            while (running && !gone) {
                try {
                    if (asleep) { rec?.release(); rec = null; Thread.sleep(300); continue }
                    // Пауза звонка: пока идёт разговор по телефону, Той не слушает.
                    if (am.mode == AudioManager.MODE_IN_CALL || am.mode == AudioManager.MODE_IN_COMMUNICATION) {
                        if (state != State.CALL) set(State.CALL)
                        rec?.release(); rec = null; Thread.sleep(500); continue
                    } else if (state == State.CALL) idle()
                    if (rec == null) {
                        rec = open(rate)
                        if (rec == null) { set(State.NO_MIC); Thread.sleep(3000); continue }
                        if (state == State.NO_MIC) idle()
                    }
                    val n = rec.read(shorts, 0, chunk)
                    if (n <= 0) { rec.release(); rec = null; Thread.sleep(200); continue }
                    var silent = true
                    for (i in 0 until n) { floats[i] = shorts[i] / 32768f; if (shorts[i].toInt() != 0) silent = false }
                    // «Зависший» микрофон: больше 3 с одних нулей — перезахват (ТЗ, раздел 5).
                    zeros = if (silent) zeros + n else 0
                    if (zeros > rate * 3) { Journal.w("mic", "одни нули 3 с, перезапуск"); rec.release(); rec = null; zeros = 0; continue }
                    // Пока Той говорит или думает, звук в слух не идёт: иначе он услышит сам себя.
                    if (state == State.SPEAKING || state == State.THINKING) continue
                    ear.accept(floats, n)
                } catch (t: Throwable) {
                    Journal.w("mic", "ошибка: $t")
                    try { rec?.release() } catch (_: Throwable) {}
                    rec = null
                    Thread.sleep(1000)
                }
            }
            rec?.release()
        }, "toy-mic").apply { priority = Thread.MAX_PRIORITY; start() }
    }

    @SuppressLint("MissingPermission")
    private fun open(rate: Int): AudioRecord? = try {
        val min = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val r = AudioRecord(Prefs.mic, rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, maxOf(min, rate))
        if (r.state != AudioRecord.STATE_INITIALIZED) { r.release(); null } else {
            if (AcousticEchoCanceler.isAvailable()) AcousticEchoCanceler.create(r.audioSessionId)?.enabled = true
            if (NoiseSuppressor.isAvailable()) NoiseSuppressor.create(r.audioSessionId)?.enabled = true
            r.startRecording()
            Journal.w("mic", "микрофон открыт, источник ${Prefs.mic}")
            r
        }
    } catch (t: Throwable) {
        Journal.w("mic", "микрофон не открылся: $t")
        null
    }

    // ---------- уведомление и кнопка поверх экрана ----------

    private fun note(s: State): Notification {
        val nm = getSystemService(NotificationManager::class.java)
        if (nm.getNotificationChannel(CH) == null) nm.createNotificationChannel(NotificationChannel(CH, "Той", NotificationManager.IMPORTANCE_LOW))
        val talk = PendingIntent.getService(this, 1, Intent(this, VoiceService::class.java).setAction(ACTION_TALK), PendingIntent.FLAG_IMMUTABLE)
        val open = PendingIntent.getActivity(this, 2, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        return Notification.Builder(this, CH)
            .setSmallIcon(R.drawable.ic_toy)
            .setContentTitle("Той")
            .setContentText(s.title)
            .setOngoing(true)
            .setContentIntent(open)
            .addAction(Notification.Action.Builder(null, "Говорить", talk).build())
            .build()
    }

    private fun showOrb(s: State) {
        if (!Settings.canDrawOverlays(this)) return
        val wm = getSystemService(WindowManager::class.java)
        val v = orb ?: View(this).also { view ->
            val size = (56 * resources.displayMetrics.density).toInt()
            val lp = WindowManager.LayoutParams(
                size, size,
                WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
                PixelFormat.TRANSLUCENT,
            ).apply { gravity = Gravity.TOP or Gravity.END; x = size / 3; y = size * 2 }
            view.setOnClickListener { talk() }
            view.setOnLongClickListener { startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); true }
            view.contentDescription = "Той: нажмите, чтобы говорить"
            try { wm.addView(view, lp); orb = view } catch (t: Throwable) { Journal.w("orb", "$t") }
        }
        v.background = GradientDrawable().apply {
            shape = GradientDrawable.OVAL
            setColor(s.color)
            setStroke((2 * resources.displayMetrics.density).toInt(), 0x334CC3C9)
        }
        v.visibility = if (s == State.SLEEP) View.GONE else View.VISIBLE
    }

    companion object {
        const val CH = "toy"
        const val ACTION_TALK = "ru.bz3x.assistant.TALK"
        const val ACTION_SAY = "ru.bz3x.assistant.SAY"
        const val ACTION_ASK = "ru.bz3x.assistant.ASK"
        @Volatile var self: VoiceService? = null
        @Volatile var state = State.LOADING
        @Volatile var partial = ""
        val lines = ArrayDeque<String>()

        fun start(ctx: Context) {
            if (!Prefs.enabled) return
            ctx.startForegroundService(Intent(ctx, VoiceService::class.java))
        }

        fun info(): String {
            val s = self ?: return "служба не запущена"
            return "слух: " + (if (s.ear.ready) "готов" + (if (s.ear.exact) ", точная модель" else ", без точной модели") else "загрузка") +
                "; голос: " + (if (s.mouth.ready) "готов" else "нет") + "; машина: " + (if (s.car.connected) "на связи" else "нет данных")
        }
    }
}
