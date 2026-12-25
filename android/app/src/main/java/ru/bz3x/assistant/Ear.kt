package ru.bz3x.assistant

import android.content.Context
import com.k2fsa.sherpa.onnx.EndpointConfig
import com.k2fsa.sherpa.onnx.EndpointRule
import com.k2fsa.sherpa.onnx.FeatureConfig
import com.k2fsa.sherpa.onnx.OfflineModelConfig
import com.k2fsa.sherpa.onnx.OfflineNemoEncDecCtcModelConfig
import com.k2fsa.sherpa.onnx.OfflineRecognizer
import com.k2fsa.sherpa.onnx.OfflineRecognizerConfig
import com.k2fsa.sherpa.onnx.OnlineModelConfig
import com.k2fsa.sherpa.onnx.OnlineRecognizer
import com.k2fsa.sherpa.onnx.OnlineRecognizerConfig
import com.k2fsa.sherpa.onnx.OnlineRecognizerResult
import com.k2fsa.sherpa.onnx.OnlineStream
import com.k2fsa.sherpa.onnx.OnlineTransducerModelConfig

/**
 * Слух без интернета. Потоковая модель слушает всё время и ищет обращение «Той»; после имени или кнопки фраза
 * собирается до 2 с тишины, а точный текст даёт GigaAM по записанному звуку этой фразы.
 */
class Ear(private val ctx: Context, private val out: Listener) {
    interface Listener {
        fun onWake()
        fun onPartial(text: String)
        fun onCommand(text: String)
        fun onSilence()
    }

    enum class Mode { OFF, WAKE, COMMAND }

    private class Word(val text: String, val start: Float, val end: Float)

    @Volatile
    var mode = Mode.OFF
        private set
    var ready = false
        private set
    var exact = false
        private set

    private lateinit var online: OnlineRecognizer
    private var offline: OfflineRecognizer? = null
    private var stream: OnlineStream? = null
    private val lock = Any()

    // Последние 30 с звука: из них берётся фраза для GigaAM.
    private val ring = FloatArray(RATE * 30)
    private var total = 0L
    private var streamStart = 0L
    private var phraseStart = -1L
    private var heard = false
    private var since = 0L
    private var wait = 8000L
    private var lastText = ""

    fun load() {
        online = OnlineRecognizer(
            ctx.assets,
            OnlineRecognizerConfig(
                featConfig = FeatureConfig(sampleRate = RATE, featureDim = 80),
                modelConfig = OnlineModelConfig(
                    transducer = OnlineTransducerModelConfig(
                        encoder = "models/kws/encoder.int8.onnx",
                        decoder = "models/kws/decoder.onnx",
                        joiner = "models/kws/joiner.int8.onnx",
                    ),
                    tokens = "models/kws/tokens.txt",
                    numThreads = 2,
                    modelType = "zipformer2",
                ),
                // Конец фразы только после 2 с тишины: паузы между словами водителя её не обрывают.
                endpointConfig = EndpointConfig(
                    rule1 = EndpointRule(false, 3.0f, 0.0f),
                    rule2 = EndpointRule(true, 2.0f, 0.0f),
                    rule3 = EndpointRule(false, 0.0f, 20.0f),
                ),
                enableEndpoint = true,
            ),
        )
        stream = online.createStream()
        try {
            offline = OfflineRecognizer(
                ctx.assets,
                OfflineRecognizerConfig(
                    modelConfig = OfflineModelConfig(
                        nemo = OfflineNemoEncDecCtcModelConfig(model = "models/asr/model.int8.onnx"),
                        tokens = "models/asr/tokens.txt",
                        numThreads = 3,
                    ),
                ),
            )
            exact = true
        } catch (t: Throwable) {
            Journal.w("ear", "GigaAM не загрузилась, команды распознаёт потоковая модель: $t")
        }
        ready = true
        Journal.w("ear", "слух готов, точная модель: $exact")
    }

    /** Ждать имя «Той». */
    fun wakeMode() = synchronized(lock) {
        mode = if (Prefs.wake) Mode.WAKE else Mode.OFF
        resetStream()
    }

    /** Слушать команду без имени: кнопка, окно диалога после ответа, подтверждение звонка. */
    fun commandMode(waitMs: Long) = synchronized(lock) {
        resetStream()
        mode = Mode.COMMAND
        heard = false
        wait = waitMs
        since = System.currentTimeMillis()
        phraseStart = total
    }

    fun off() = synchronized(lock) { mode = Mode.OFF }

    fun accept(samples: FloatArray, n: Int) {
        if (!ready) return
        synchronized(lock) {
            if (mode == Mode.OFF) return
            for (i in 0 until n) ring[((total + i) % ring.size).toInt()] = samples[i]
            total += n
            val s = stream ?: return
            s.acceptWaveform(if (n == samples.size) samples else samples.copyOf(n), RATE)
            while (online.isReady(s)) online.decode(s)
            val r = online.getResult(s)
            val text = r.text.trim().lowercase()
            if (mode == Mode.WAKE) {
                findName(r)?.let { (startSec, rest) ->
                    mode = Mode.COMMAND
                    heard = rest.isNotBlank()
                    wait = 8000L
                    since = System.currentTimeMillis()
                    phraseStart = streamStart + (startSec * RATE).toLong() - RATE / 4
                    lastText = ""
                    out.onWake()
                }
            } else if (mode == Mode.COMMAND && text.isNotEmpty() && text != lastText) {
                lastText = text
                heard = true
                out.onPartial(Words.stripName(text))
            }
            if (online.isEndpoint(s)) {
                if (mode == Mode.COMMAND && heard) finish(text) else if (mode == Mode.WAKE) resetStream()
            }
            if (mode == Mode.COMMAND && !heard && System.currentTimeMillis() - since > wait) {
                mode = Mode.OFF
                out.onSilence()
            }
        }
    }

    private fun finish(streamText: String) {
        mode = Mode.OFF
        val from = maxOf(phraseStart, total - ring.size + 1, streamStart)
        val len = (total - from).toInt().coerceAtLeast(0)
        var text = ""
        if (offline != null && len > RATE / 2 && !hot()) {
            val audio = FloatArray(len) { ring[((from + it) % ring.size).toInt()] }
            try {
                val st = offline!!.createStream()
                st.acceptWaveform(audio, RATE)
                offline!!.decode(st)
                text = offline!!.getResult(st).text.trim()
                st.release()
            } catch (t: Throwable) {
                Journal.w("ear", "GigaAM: $t")
            }
        }
        if (text.isBlank()) text = streamText
        text = Words.stripName(text).trim().trimEnd('.')
        resetStream()
        if (text.isBlank()) out.onSilence() else out.onCommand(text)
    }

    // При перегреве магнитолы тяжёлая модель не запускается (ТЗ: термоконтроль).
    private fun hot(): Boolean = try {
        val pm = ctx.getSystemService(android.os.PowerManager::class.java)
        pm.currentThermalStatus >= android.os.PowerManager.THERMAL_STATUS_SEVERE
    } catch (_: Throwable) {
        false
    }

    private fun resetStream() {
        stream?.let { online.reset(it) }
        streamStart = total
        lastText = ""
    }

    /** Имя по словам с отметками времени: «Той» после паузы 0,5 с или в начале фразы, дальше не «же». */
    private fun findName(r: OnlineRecognizerResult): Pair<Float, String>? {
        val ws = words(r)
        if (ws.isEmpty()) return null
        val now = (total - streamStart).toFloat() / RATE
        for (i in ws.indices) {
            if (!Words.isName(ws[i].text)) continue
            var j = i
            if (i > 0 && Words.isCall(ws[i - 1].text)) j = i - 1
            val gapOk = j == 0 || ws[j].start - ws[j - 1].end >= 0.5f
            if (!gapOk) continue
            val next = ws.getOrNull(i + 1)
            if (next == null && now - ws[i].end < 0.6f) return null
            if (next != null && Words.blocksName(next.text)) continue
            return ws[j].start to ws.drop(i + 1).joinToString(" ") { it.text }
        }
        return null
    }

    private fun words(r: OnlineRecognizerResult): List<Word> {
        val out = mutableListOf<Word>()
        val toks = r.tokens
        val ts = r.timestamps
        if (toks.isEmpty()) {
            // Модель без отметок времени: имя ищется только в начале фразы.
            val rest = Words.afterName(r.text) ?: return out
            out += Word("той", 0f, 0.3f)
            rest.split(' ').filter { it.isNotBlank() }.forEach { out += Word(it, 0.4f, 0.5f) }
            return out
        }
        val cur = StringBuilder()
        var start = 0f
        var end = 0f
        for (i in toks.indices) {
            val t = toks[i]
            val at = ts.getOrElse(i) { end }
            val newWord = t.startsWith("▁") || t.startsWith(" ")
            if (newWord && cur.isNotEmpty()) {
                out += Word(cur.toString(), start, end)
                cur.clear()
            }
            if (cur.isEmpty()) start = at
            cur.append(t.trimStart('▁', ' '))
            end = at + 0.08f
        }
        if (cur.isNotEmpty()) out += Word(cur.toString(), start, end)
        return out
    }

    companion object {
        const val RATE = 16000
    }
}
