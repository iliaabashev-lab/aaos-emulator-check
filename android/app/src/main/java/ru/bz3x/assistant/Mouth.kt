package ru.bz3x.assistant

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioTrack
import com.k2fsa.sherpa.onnx.OfflineTts
import com.k2fsa.sherpa.onnx.OfflineTtsConfig
import com.k2fsa.sherpa.onnx.OfflineTtsModelConfig
import com.k2fsa.sherpa.onnx.OfflineTtsVitsModelConfig
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import kotlin.math.PI
import kotlin.math.sin

/**
 * Голос. Уровень 1 из ТЗ — пак готовых дикторских фраз (папка voicepack, её кладёт студия); уровень 2 — Piper
 * для любого текста без интернета. Музыка на время ответа приглушается, а не останавливается.
 */
class Mouth(private val ctx: Context) {
    private var tts: OfflineTts? = null
    private val am = ctx.getSystemService(AudioManager::class.java)
    private val maker = Executors.newSingleThreadExecutor()
    private val attrs = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_ASSISTANT)
        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
        .build()
    private val focus = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
        .setAudioAttributes(attrs)
        .build()

    @Volatile
    private var stopped = false
    private var track: AudioTrack? = null
    var ready = false
        private set

    fun load() {
        try {
            val data = copyEspeak()
            tts = OfflineTts(
                ctx.assets,
                OfflineTtsConfig(
                    model = OfflineTtsModelConfig(
                        vits = OfflineTtsVitsModelConfig(
                            model = "models/tts/model.onnx",
                            tokens = "models/tts/tokens.txt",
                            dataDir = data,
                        ),
                        numThreads = 2,
                    ),
                    maxNumSentences = 1,
                ),
            )
            ready = true
            Journal.w("mouth", "голос готов")
        } catch (t: Throwable) {
            Journal.w("mouth", "голос не загрузился: $t")
        }
    }

    // espeak-ng читает словари только с диска, поэтому они один раз копируются из APK.
    private fun copyEspeak(): String {
        val dst = File(ctx.filesDir, "espeak-ng-data")
        val mark = File(dst, ".version")
        val ver = ctx.packageManager.getPackageInfo(ctx.packageName, 0).longVersionCode.toString()
        if (mark.exists() && mark.readText() == ver) return dst.absolutePath
        dst.deleteRecursively()
        copyAssets("espeak-ng-data", dst)
        mark.writeText(ver)
        return dst.absolutePath
    }

    private fun copyAssets(path: String, dst: File) {
        val list = ctx.assets.list(path) ?: emptyArray()
        if (list.isEmpty()) {
            dst.parentFile?.mkdirs()
            ctx.assets.open(path).use { i -> dst.outputStream().use { o -> i.copyTo(o) } }
            return
        }
        dst.mkdirs()
        for (name in list) copyAssets("$path/$name", File(dst, name))
    }

    fun stop() {
        stopped = true
        try {
            track?.pause()
            track?.flush()
        } catch (_: Exception) {
        }
    }

    /** Короткий сигнал «слушаю» после имени. */
    fun beep() {
        stopped = false
        pack("wake")?.let { play(it.first, it.second); return }
        val sr = 22050
        val n = sr * 12 / 100
        val s = FloatArray(n) { i -> (0.25 * sin(2 * PI * 880 * i / sr) * (1 - i.toDouble() / n)).toFloat() }
        play(s, sr)
    }

    /** Сказать фразу. key — имя фразы в паке дикторского голоса: если она там есть, звучит запись. */
    fun say(text: String, key: String? = null) {
        stopped = false
        val clean = Words.forSpeech(text)
        if (clean.isBlank()) return
        // Во время звонка система фокус не даёт: говорить поверх собеседника нельзя.
        if (am.requestAudioFocus(focus) != AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            Journal.w("mouth", "звук занят (звонок?), фраза не сказана: ${clean.take(60)}")
            return
        }
        var next: Future<Pair<FloatArray, Int>>? = null
        try {
            val rec = key?.let { pack(it) }
            if (rec != null) {
                play(rec.first, rec.second)
                return
            }
            val engine = tts ?: run {
                Journal.w("mouth", "голос не загружен, фраза не сказана: ${clean.take(60)}")
                return
            }
            val parts = Words.sentences(clean)
            if (parts.isEmpty()) return
            next = maker.submit<Pair<FloatArray, Int>> { gen(engine, parts[0]) }
            for (i in parts.indices) {
                // Зависший синтез не должен держать фокус и службу: на фразу даётся GEN_TIMEOUT_S.
                val cur = next?.get(GEN_TIMEOUT_S, TimeUnit.SECONDS) ?: break
                next = if (i + 1 < parts.size) maker.submit<Pair<FloatArray, Int>> { gen(engine, parts[i + 1]) } else null
                if (stopped) break
                play(cur.first, cur.second)
            }
        } catch (t: TimeoutException) {
            Journal.w("mouth", "синтез фразы дольше $GEN_TIMEOUT_S с, озвучка прервана")
        } catch (t: Throwable) {
            Journal.w("mouth", "озвучка: $t")
        } finally {
            next?.cancel(true)
            am.abandonAudioFocusRequest(focus)
        }
    }

    /** Остановить звук и освободить синтез: зовёт служба в onDestroy и загрузка, если службу уже остановили. */
    @Synchronized
    fun close() {
        stop()
        maker.shutdownNow()
        try {
            if (maker.awaitTermination(2, TimeUnit.SECONDS)) tts?.free()
            else Journal.w("mouth", "синтез не остановился за 2 с, движок не освобождён")
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        }
        tts = null
        ready = false
    }

    private fun gen(engine: OfflineTts, s: String): Pair<FloatArray, Int> {
        val a = engine.generate(s, 0, Prefs.speed)
        return a.samples to a.sampleRate
    }

    private fun play(samples: FloatArray, rate: Int) {
        if (samples.isEmpty() || stopped) return
        val min = AudioTrack.getMinBufferSize(rate, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_FLOAT)
        val t = AudioTrack.Builder()
            .setAudioAttributes(attrs)
            .setAudioFormat(
                AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_FLOAT)
                    .setSampleRate(rate)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build(),
            )
            .setTransferMode(AudioTrack.MODE_STREAM)
            .setBufferSizeInBytes(maxOf(min, rate))
            .build()
        track = t
        try {
            t.play()
            var off = 0
            while (off < samples.size && !stopped) {
                val w = t.write(samples, off, minOf(4096, samples.size - off), AudioTrack.WRITE_BLOCKING)
                if (w <= 0) break
                off += w
            }
            // Дождаться, пока прозвучит хвост буфера: иначе конец фразы обрезается.
            val until = System.currentTimeMillis() + 3000
            while (!stopped && t.playbackHeadPosition < off && System.currentTimeMillis() < until) Thread.sleep(20)
        } finally {
            try {
                t.stop()
            } catch (_: Exception) {
            }
            t.release()
            track = null
        }
    }

    /** Запись из пака: voicepack/<key>/, файлы wav, 16 бит, моно. Несколько вариантов звучат по очереди случайно. */
    private fun pack(key: String): Pair<FloatArray, Int>? {
        val dir = File(ctx.getExternalFilesDir("voicepack"), key)
        val files = dir.listFiles { f -> f.name.endsWith(".wav") }?.takeIf { it.isNotEmpty() } ?: return null
        return try {
            wav(files.random())
        } catch (t: Throwable) {
            Journal.w("mouth", "пак $key: $t")
            null
        }
    }

    /** WAV из пака: PCM 16 бит, моно. Битый или чужой формат даёт ошибку, а не мусор в динамиках. */
    private fun wav(f: File): Pair<FloatArray, Int> {
        val b = ByteBuffer.wrap(f.readBytes()).order(ByteOrder.LITTLE_ENDIAN)
        val limit = b.limit()
        if (limit < 12 || String(ByteArray(4) { b.get(it) }, Charsets.US_ASCII) != "RIFF" ||
            String(ByteArray(4) { b.get(8 + it) }, Charsets.US_ASCII) != "WAVE"
        ) error("не WAV")
        var rate = 0
        var pos = 12
        while (pos + 8 <= limit) {
            val id = String(ByteArray(4) { b.get(pos + it) }, Charsets.US_ASCII)
            val size = b.getInt(pos + 4)
            if (size < 0) error("кусок $id с отрицательной длиной")
            if (id == "fmt ") {
                if (size < 16 || pos + 8 + 16 > limit) error("короткий заголовок fmt")
                val format = b.getShort(pos + 8).toInt()
                val channels = b.getShort(pos + 10).toInt()
                val bits = b.getShort(pos + 22).toInt()
                if (format != 1 || channels != 1 || bits != 16) error("нужен PCM 16 бит моно, а здесь формат $format, каналов $channels, бит $bits")
                rate = b.getInt(pos + 12)
                if (rate !in 8000..48000) error("частота $rate")
            }
            if (id == "data") {
                if (rate == 0) error("данные раньше заголовка fmt")
                val n = minOf(size, limit - pos - 8) / 2
                return FloatArray(n) { b.getShort(pos + 8 + it * 2) / 32768f } to rate
            }
            // Длина куска до 2 ГБ: сумма в Long, чтобы не уйти в отрицательное смещение.
            val step = 8L + size + (size and 1)
            if (pos + step > limit) break
            pos += step.toInt()
        }
        error("в файле нет звука")
    }

    companion object {
        const val GEN_TIMEOUT_S = 20L
    }
}
