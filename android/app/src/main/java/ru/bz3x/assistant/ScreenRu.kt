package ru.bz3x.assistant

import android.accessibilityservice.AccessibilityService
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.PixelFormat
import android.graphics.Rect
import android.graphics.RectF
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.SystemClock
import android.text.Layout
import android.text.StaticLayout
import android.text.TextPaint
import android.text.TextUtils
import android.view.Display
import android.view.View
import android.view.WindowManager
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import android.view.accessibility.AccessibilityWindowInfo
import org.json.JSONObject
import java.io.File
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

/**
 * Перевод экрана: штатные приложения машины остаются как есть, а поверх каждой китайской надписи рисуется русская.
 * Прошивка и чужие приложения не меняются, нажатия проходят сквозь слой к настоящим кнопкам. Надписи читаются через
 * спецвозможности, перевод берётся из словаря в APK, интернет не нужен.
 *
 * Работает сам после включения машины: службу CarUi запускает система. Выключается на экране Той.
 */
class ScreenRu(private val svc: CarUi) {
    private class Label(
        val text: String, val box: Rect, val cover: RectF, val layout: StaticLayout, val x: Float, val y: Float,
        val patch: RectF, var bg: Int, var fg: Int, var colored: Boolean, val pkg: String,
        /** Высота строки; 0, если где стоят буквы, неизвестно. */
        val line: Float,
    ) {
        /** На снимке экрана надписи нет: её закрывает шапка или другой элемент. Перевод тогда не рисуется. */
        var hidden = false
        var tries = 0

        /** Нужен ещё один снимок: цвета не подобраны или надпись пока закрыта. Попыток не больше TRIES. */
        val waiting get() = (hidden || !colored) && tries < TRIES
    }

    private val ui = Handler(Looper.getMainLooper())
    private val thread = HandlerThread("screen-ru").apply { start() }
    private val work = Handler(thread.looper)
    private val layer = Layer(svc)
    private var added = false
    private var zh: Zh? = null
    private var labels: Map<String, Label> = emptyMap()
    private val palette = HashMap<String, Pair<Int, Int>>()
    private val missed = HashSet<String>()
    private var gap = 250L
    private var lastScan = 0L
    private var lastShot = 0L
    private var failures = 0
    @Volatile private var planned = false
    // Экран сменился: снимок, заказанный для прежнего, уже не показывается.
    @Volatile private var epoch = 0
    @Volatile private var recolor = false
    /** Снимок экрана не даётся: надписи рисуются без проверки. */
    @Volatile private var blind = false
    @Volatile private var closed = false
    /** Номер прохода: снимок, который пришёл после следующего прохода, старые надписи уже не возвращает. */
    private var turn = 0
    /** Отложенный снимок один: новый проход заменяет его своим. */
    private var shot: Runnable? = null
    /** Слой перевода не открылся: до этого времени не пробовать снова. */
    private var layerAfter = 0L

    private val scan = Runnable {
        planned = false
        if (closed) return@Runnable
        try {
            pass()
            failures = 0
        } catch (t: Throwable) {
            // Чужой экран мог исчезнуть посреди чтения. Старые надписи убираются: лучше китайский, чем неверный.
            show(emptyMap())
            failures++
            if (failures == 1) Journal.w("screen", "чтение экрана: $t")
            lastScan = SystemClock.uptimeMillis()
            if (failures >= 20) {
                // Не насовсем: машина может неделями не выключаться полностью, а сбой чужого экрана проходит.
                failures = 0
                gap = PAUSE
                Journal.w("screen", "перевод экрана: пауза ${PAUSE / 1000} с после повторных ошибок")
            }
            plan(0)
        }
    }

    init {
        work.post {
            try {
                zh = svc.assets.open("zh-ru.tsv").bufferedReader().useLines { Zh(it) }
                Journal.w("screen", "перевод экрана: словарь ${zh?.size}, включён: ${Prefs.screenRu}")
            } catch (t: Throwable) {
                Journal.w("screen", "словарь не читается: $t")
            }
        }
        plan(500)
    }

    fun close() {
        closed = true
        work.removeCallbacksAndMessages(null)
        ui.post {
            if (added) try { manager().removeViewImmediate(layer) } catch (_: Exception) {}
            added = false
        }
        thread.quitSafely()
    }

    /** Переключатель на экране Той. */
    fun refresh() {
        work.post { labels = emptyMap(); show(emptyMap()) }
        plan(100)
    }

    fun onEvent(e: AccessibilityEvent) {
        if (closed || !Prefs.screenRu) return
        if (e.packageName?.toString() == svc.packageName) {
            // Открылся экран самого Тоя: надписи прежнего экрана убираются.
            if (e.eventType == AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED) plan(60)
            return
        }
        when (e.eventType) {
            AccessibilityEvent.TYPE_WINDOW_STATE_CHANGED -> {
                hide()
                recolor = true
                plan(60)
                // Экран часто доезжает анимацией: второй проход ставит надписи на окончательные места.
                work.postDelayed({ plan(0) }, 600)
            }
            AccessibilityEvent.TYPE_VIEW_SCROLLED -> {
                hide()
                work.removeCallbacks(scan)
                planned = false
                plan(180)
            }
            // Нажатая вкладка меняет цвет фона.
            AccessibilityEvent.TYPE_VIEW_CLICKED -> { recolor = true; plan(300) }
            AccessibilityEvent.TYPE_WINDOWS_CHANGED, AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED -> plan(120)
        }
    }

    /** Проход не чаще gap: чтение большого экрана занимает десятки миллисекунд, магнитола не должна тормозить. */
    private fun plan(delay: Long) {
        if (closed || planned) return
        planned = true
        val wait = max(delay, lastScan + gap - SystemClock.uptimeMillis())
        work.postDelayed(scan, wait)
    }

    private fun hide() {
        epoch++
        ui.post { layer.labels = emptyList() }
    }

    private fun show(now: Map<String, Label>) {
        labels = now
        // Снимок ещё не сделан, а надпись ложится на соседнюю: возможно, она под шапкой. До снимка она не рисуется.
        val list = now.values.filter { a ->
            !a.hidden && (a.colored || blind || now.values.none { it !== a && !it.hidden && RectF.intersects(it.patch, a.patch) })
        }
        shown = list.size
        ui.post {
            if (closed) return@post
            if (!added && list.isNotEmpty() && SystemClock.uptimeMillis() >= layerAfter) {
                try {
                    manager().addView(layer, layer.params())
                    added = true
                } catch (t: Throwable) {
                    Journal.w("screen", "слой перевода не открылся: $t")
                    layerAfter = SystemClock.uptimeMillis() + PAUSE
                    return@post
                }
            }
            layer.labels = list
        }
    }

    private fun manager() = svc.getSystemService(Context.WINDOW_SERVICE) as WindowManager

    // ---------- чтение экрана ----------

    private class Found(val node: AccessibilityNodeInfo, val text: String, val box: Rect, val parent: Rect, val pkg: String)

    private fun pass() {
        val dict = zh ?: return
        turn++
        shot?.let { work.removeCallbacks(it) }
        shot = null
        if (!Prefs.screenRu) { if (labels.isNotEmpty()) show(emptyMap()); return }
        val started = SystemClock.uptimeMillis()
        val found = ArrayList<Found>()
        val solid = ArrayList<Rect>()
        val above = ArrayList<Rect>()
        var screen = Rect()
        // Окна идут сверху вниз: надпись под открытым поверх неё окном не рисуется.
        for (w in svc.windows.sortedByDescending { it.layer }) {
            val area = Rect().also { w.getBoundsInScreen(it) }
            if (w.type == AccessibilityWindowInfo.TYPE_ACCESSIBILITY_OVERLAY) continue
            val root = w.root
            if (root == null) continue
            if (root.packageName?.toString() == svc.packageName) {
                // Экраны Тоя уже русские, а в списке «Что пишет приборка» нужны сами иероглифы.
                if (w.type == AccessibilityWindowInfo.TYPE_APPLICATION) above += area
                continue
            }
            if (area.width() * area.height() > screen.width() * screen.height()) screen = area
            if (w.type != AccessibilityWindowInfo.TYPE_INPUT_METHOD) {
                val before = found.size
                visit(root, root, area, above, found, solid, 0)
                // Прозрачное окно во весь экран без надписей ничего не закрывает.
                if (found.size == before && root.childCount == 0) continue
            }
            above += area
        }
        val next = LinkedHashMap<String, Label>()
        val fresh = ArrayList<Label>()
        for (f in found) {
            val id = "${f.pkg}|${f.box.flattenToString()}|${f.text}"
            val old = labels[id]
            val l = old ?: run {
                val ru = dict.tr(f.text)
                if (ru == null) { miss(f); null } else label(f, ru, solid)
            } ?: continue
            next[id] = l
            // Прежняя надпись тоже может быть без цветов: её снимок отменила прокрутка или смена экрана.
            if (!l.colored && l.waiting) fresh += l
        }
        val took = SystemClock.uptimeMillis() - started
        // Чтение экрана занимает не больше пятой части времени одного ядра.
        gap = (took * 4).coerceIn(250, 2000)
        lastScan = SystemClock.uptimeMillis()
        val now = epoch
        val need = recolor && next.isNotEmpty() || next.values.any { it.waiting }
        // Android 11 даёт снимок экрана не чаще раза в секунду.
        val wait = lastShot + 1050 - lastScan
        if (!need || wait > 0) {
            show(next)
            if (need) shot = Runnable { if (!closed && now == epoch) paint(fresh, next, now) }.also { work.postDelayed(it, wait) }
        } else {
            // Цвета берутся со снимка экрана. Пока их нет, надписи этого экрана не показываются (доли секунды).
            paint(fresh, next, now)
        }
    }

    private fun visit(n: AccessibilityNodeInfo, parent: AccessibilityNodeInfo, area: Rect, above: List<Rect>, found: MutableList<Found>, solid: MutableList<Rect>, depth: Int) {
        if (depth > 60 || !n.isVisibleToUser) return
        val b = Rect().also { n.getBoundsInScreen(it) }
        val text = n.text?.toString().orEmpty()
        val kids = n.childCount
        if (!b.isEmpty && Rect.intersects(b, area) && above.none { it.contains(b.centerX(), b.centerY()) }) {
            if (kids == 0 || text.isNotEmpty()) solid += b
            if (text.isNotEmpty() && !n.isEditable && !n.isPassword && Zh.has(text)) {
                val p = Rect().also { parent.getBoundsInScreen(it) }
                found += Found(n, text, b, if (p.contains(b)) p else b, n.packageName?.toString().orEmpty())
            }
        }
        for (i in 0 until kids) n.getChild(i)?.let { visit(it, n, area, above, found, solid, depth + 1) }
    }

    /** Непереведённые надписи пишутся в папку Той: студия забирает их, и словарь пополняется. Звонки и сообщения пропускаются. */
    private fun miss(f: Found) {
        if (missed.size >= 3000 || f.text.length > 200 || PRIVATE.containsMatchIn(f.pkg) || !missed.add(f.pkg + f.text)) return
        misses = missed.size
        try {
            File(svc.getExternalFilesDir("ui"), "untranslated.jsonl").apply { if (length() > 1_000_000) delete() }
                .appendText(JSONObject().put("pkg", f.pkg).put("id", f.node.viewIdResourceName ?: "").put("t", f.text).toString() + "\n")
        } catch (_: Exception) {
        }
    }

    // ---------- размещение ----------

    /** Где на самом деле стоят буквы: TextView отдаёт рамку каждой, иначе берётся вся рамка элемента. */
    private fun ink(f: Found): Pair<RectF, Float>? {
        val key = AccessibilityNodeInfo.EXTRA_DATA_TEXT_CHARACTER_LOCATION_KEY
        if (key !in f.node.availableExtraData) return null
        val args = Bundle().apply {
            putInt(AccessibilityNodeInfo.EXTRA_DATA_TEXT_CHARACTER_LOCATION_ARG_START_INDEX, 0)
            putInt(AccessibilityNodeInfo.EXTRA_DATA_TEXT_CHARACTER_LOCATION_ARG_LENGTH, min(f.text.length, 200))
        }
        if (!f.node.refreshWithExtraData(key, args)) return null
        val all = f.node.extras.getParcelableArray(key)?.mapNotNull { it as? RectF }?.filter { it.width() > 0 && it.height() > 0 } ?: return null
        if (all.isEmpty()) return null
        val u = RectF(all[0]).apply { all.forEach { union(it) } }
        return if (u.intersect(RectF(f.box))) u to all[0].height() else null
    }

    private fun label(f: Found, ru: String, solid: List<Rect>): Label? {
        val got = ink(f)
        val b = f.box
        val cover = got?.first ?: RectF(b)
        val line = got?.second ?: min(b.height().toFloat(), 40 * svc.resources.displayMetrics.density)
        // Надпись, от которой видна только полоска (список под краем экрана), не трогаем.
        if (cover.height() < 8 || cover.width() < 8 || cover.height() < line * 0.6f) return null
        val left = cover.left - b.left
        val right = b.right - cover.right
        val hug = left + right < b.width() * 0.15f + 8
        val frame = if (hug) f.parent else b
        val gapL = cover.left - frame.left
        val gapR = frame.right - cover.right
        val center = abs(gapL - gapR) < max(frame.width() * 0.12f, 6f)
        // Русский длиннее: место добавляется до соседних элементов в той же строке, но не дальше родителя.
        var roomL = min(b.left.toFloat(), cover.left)
        var roomR = max(b.right.toFloat(), cover.right)
        var limL = f.parent.left.toFloat() + 2
        var limR = f.parent.right.toFloat() - 2
        for (s in solid) {
            if (s == b || s.contains(b) || min(s.bottom, b.bottom) - max(s.top, b.top) < b.height() * 0.3f) continue
            if (s.right <= b.left + 2) limL = max(limL, s.right + 4f)
            if (s.left >= b.right - 2) limR = min(limR, s.left - 4f)
        }
        if (center) {
            val grow = min(roomL - limL, limR - roomR).coerceAtLeast(0f)
            roomL -= grow; roomR += grow
        } else roomR = max(roomR, limR)
        val width = (roomR - roomL).toInt()
        if (width < 16) return null
        val height = max(b.height().toFloat(), cover.height()) + 2
        val paint = TextPaint(Paint.ANTI_ALIAS_FLAG or Paint.SUBPIXEL_TEXT_FLAG)
        val full = (line * 0.78f).coerceIn(12f, 160f)
        val align = if (center) Layout.Alignment.ALIGN_CENTER else Layout.Alignment.ALIGN_NORMAL
        var layout: StaticLayout? = null
        var scale = 1f
        while (scale > 0.5f) {
            paint.textSize = full * scale
            val rows = max(1, (height / (paint.fontMetrics.descent - paint.fontMetrics.ascent)).toInt())
            val l = build(ru, paint, width, align, rows)
            val cut = l.getEllipsisCount(l.lineCount - 1) > 0 || l.lineCount > rows
            // Перенос посреди слова выдаёт строка без пробела на конце, поэтому каждое слово должно помещаться целиком.
            val fits = ru.split(' ', '\n', '-').all { paint.measureText(it) <= width }
            layout = l
            if (!cut && fits && l.height <= height * 1.08f) break
            scale -= 0.07f
        }
        val l = layout ?: return null
        var tl = Float.MAX_VALUE
        var tr = 0f
        for (i in 0 until l.lineCount) { tl = min(tl, l.getLineLeft(i)); tr = max(tr, l.getLineRight(i)) }
        val x = if (center) roomL else cover.left.coerceAtMost(roomR - (tr - tl))
        val y = cover.centerY() - l.height / 2f
        val patch = RectF(cover).apply { union(RectF(x + tl, y, x + tr, y + l.height)); inset(-3f, -1f) }
        val known = palette[f.pkg]
        return Label(ru, b, cover, l, x, y, patch, known?.first ?: DARK, known?.second ?: LIGHT, false, f.pkg, got?.second ?: 0f)
    }

    private fun build(t: String, p: TextPaint, width: Int, a: Layout.Alignment, rows: Int) =
        StaticLayout.Builder.obtain(t, 0, t.length, TextPaint(p), width).setAlignment(a).setIncludePad(false)
            .setMaxLines(rows).setEllipsize(TextUtils.TruncateAt.END).build()

    // ---------- цвета ----------

    private fun paint(fresh: List<Label>, next: Map<String, Label>, now: Int) {
        lastShot = SystemClock.uptimeMillis()
        recolor = false
        val mine = turn
        fun done() {
            if (now != epoch || closed) return
            // Пока снимок делался, экран прочитан заново: next устарел, цвета подхватит новый проход.
            if (mine != turn) { plan(0); return }
            show(next)
            // Экран мог ещё проявляться: скрытые надписи проверяются снова.
            if (next.values.any { it.waiting }) work.postDelayed({ if (now == epoch) plan(0) }, 1100)
        }
        svc.takeScreenshot(Display.DEFAULT_DISPLAY, { work.post(it) }, object : AccessibilityService.TakeScreenshotCallback {
            override fun onSuccess(s: AccessibilityService.ScreenshotResult) {
                blind = false
                val buffer = s.hardwareBuffer
                try {
                    val hw = Bitmap.wrapHardwareBuffer(buffer, s.colorSpace)
                    val bmp = hw?.copy(Bitmap.Config.ARGB_8888, false)
                    hw?.recycle()
                    if (bmp != null) {
                        for (l in fresh) colors(bmp, l)
                        for (l in next.values) if (l.colored && l !in fresh) { if (l.hidden) colors(bmp, l) else recheck(bmp, l) }
                        // Защищённый экран на снимке целиком чёрный, по нему о надписях судить нельзя.
                        if (next.values.all { it.hidden && it.tries >= TRIES && it.bg == Color.BLACK }) next.values.forEach { it.hidden = false }
                        bmp.recycle()
                    }
                } catch (t: Throwable) {
                    Journal.w("screen", "цвета экрана: $t")
                } finally {
                    buffer.close()
                }
                done()
            }

            override fun onFailure(code: Int) {
                if (code != AccessibilityService.ERROR_TAKE_SCREENSHOT_INTERVAL_TIME_SHORT) {
                    blind = true
                    fresh.forEach { it.tries++ }
                }
                done()
            }
        })
    }

    /** Самый частый цвет вокруг рамки. */
    private fun around(bmp: Bitmap, r: Rect): Int? {
        val votes = HashMap<Int, IntArray>()
        fun vote(x: Int, y: Int) {
            if (x !in 0 until bmp.width || y !in 0 until bmp.height) return
            val c = bmp.getPixel(x, y)
            val v = votes.getOrPut(c and 0xF0F0F0) { IntArray(4) }
            v[0]++; v[1] += Color.red(c); v[2] += Color.green(c); v[3] += Color.blue(c)
        }
        val step = max(2, r.width() / 60)
        for (x in r.left..r.right step step) { vote(x, r.top - 1); vote(x, r.bottom + 1) }
        for (y in r.top..r.bottom step 3) { vote(r.left - 3, y); vote(r.right + 3, y) }
        val best = votes.values.maxByOrNull { it[0] } ?: return null
        return Color.rgb(best[1] / best[0], best[2] / best[0], best[3] / best[0])
    }

    private fun far(a: Int, b: Int) = abs(Color.red(a) - Color.red(b)) + abs(Color.green(a) - Color.green(b)) + abs(Color.blue(a) - Color.blue(b))

    private fun contrast(bg: Int) = if (Color.luminance(bg) > 0.4f) 0xFF15181C.toInt() else LIGHT

    /** Надпись уже закрыта переводом: виден только фон вокруг. Сменился он — меняются подложка и буквы. */
    private fun recheck(bmp: Bitmap, l: Label) {
        val bg = around(bmp, Rect().also { l.patch.roundOut(it) }) ?: return
        if (far(bg, l.bg) < 48) return
        l.bg = bg
        l.fg = contrast(bg)
    }

    /** Фон берётся вокруг надписи. Цвет букв: самый далёкий от фона цвет внутри неё. */
    private fun colors(bmp: Bitmap, l: Label) {
        l.tries++
        val r = Rect().also { l.cover.roundOut(it) }
        val bg = around(bmp, r) ?: return
        var fg = bg
        var most = 0
        // Самая заметная точка каждой строки: по ним видно, какая часть букв на экране не закрыта.
        val rows = IntArray(r.height() / 2 + 1)
        // Соседний перевод уже нарисован и попал на снимок: его буквы не доказывают, что видна эта надпись.
        val drawn = labels.values.filter { it !== l && !it.hidden && RectF.intersects(it.patch, l.cover) }.map { it.patch }
        for (y in r.top until r.bottom step 2) for (x in r.left until r.right step 2) {
            if (x !in 0 until bmp.width || y !in 0 until bmp.height) continue
            if (drawn.any { it.contains(x.toFloat(), y.toFloat()) }) continue
            val c = bmp.getPixel(x, y)
            val d = far(c, bg)
            val at = (y - r.top) / 2
            if (d > rows[at]) rows[at] = d
            if (d > most) { most = d; fg = c or (0xFF shl 24) }
        }
        l.hidden = Ink.hidden(rows, most, l.line / 2)
        l.bg = bg
        // Буквы почти сливаются с фоном: берётся чёрный или белый, русский текст должен читаться.
        l.fg = if (most >= 150) fg else contrast(bg)
        l.colored = true
        palette[l.pkg] = l.bg to l.fg
    }

    /** Слой поверх экрана: нажатия проходят сквозь него, для спецвозможностей он невидим. */
    private class Layer(ctx: Context) : View(ctx) {
        var labels: List<Label> = emptyList()
            set(v) {
                if (field.isEmpty() && v.isEmpty()) return
                field = v
                invalidate()
            }
        private val fill = Paint(Paint.ANTI_ALIAS_FLAG)
        private val at = IntArray(2)

        init {
            importantForAccessibility = IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
        }

        fun params() = WindowManager.LayoutParams(
            WindowManager.LayoutParams.MATCH_PARENT, WindowManager.LayoutParams.MATCH_PARENT,
            WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS or
                WindowManager.LayoutParams.FLAG_HARDWARE_ACCELERATED,
            PixelFormat.TRANSLUCENT,
        ).apply {
            title = "Той: перевод экрана"
            layoutInDisplayCutoutMode = WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS
        }

        override fun onDraw(c: Canvas) {
            if (labels.isEmpty()) return
            getLocationOnScreen(at)
            c.translate(-at[0].toFloat(), -at[1].toFloat())
            // Сначала все подложки, потом тексты: подложка соседа не закрывает готовую надпись.
            for (l in labels) { fill.color = l.bg; c.drawRoundRect(l.patch, 3f, 3f, fill) }
            for (l in labels) {
                l.layout.paint.color = l.fg
                c.save()
                c.translate(l.x, l.y)
                l.layout.draw(c)
                c.restore()
            }
        }
    }

    companion object {
        /** Для StatusReceiver: сколько надписей закрыто сейчас и сколько встретилось без перевода. */
        @Volatile var shown = 0
            private set
        @Volatile var misses = 0
            private set
        private const val TRIES = 4
        private const val PAUSE = 30_000L
        private const val DARK = 0xFF1B1F25.toInt()
        private const val LIGHT = 0xFFF1F3F5.toInt()
        private val PRIVATE = Regex("dialer|call|contact|messag|sms|wechat|wwecom", RegexOption.IGNORE_CASE)
    }
}
